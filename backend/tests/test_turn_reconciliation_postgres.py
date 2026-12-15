"""Opt-in PostgreSQL tests for uncertain-operation reconciliation."""

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import unittest
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from app.database.base import Base
from app.models.business import Business
from app.models.conversation_message import ConversationMessage
from app.models.conversation_session import ConversationSession
from app.models.conversation_tool_operation import ConversationToolOperation
from app.models.conversation_turn import ConversationTurn
from app.models.customer import Customer
from app.services.conversation_service import create_conversation_session
from app.services.conversation_tool_operation_service import (
    recover_pending_tool_operations,
    resolve_turn_operation_reconciliation,
)
from app.services.conversation_turn_service import (
    ConversationTurnClaim,
    claim_conversation_turn,
)


class TurnReconciliationPostgreSQLTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raw_url = os.getenv("RECEPTIAI_POSTGRES_TEST_URL")
        if not raw_url:
            raise unittest.SkipTest(
                "Set RECEPTIAI_POSTGRES_TEST_URL to run PostgreSQL "
                "reconciliation tests."
            )
        try:
            url = make_url(raw_url)
        except Exception:
            raise RuntimeError(
                "RECEPTIAI_POSTGRES_TEST_URL is not a valid SQLAlchemy URL."
            ) from None
        if url.get_backend_name() != "postgresql" or url.database != "receptiai_test":
            raise RuntimeError(
                "PostgreSQL reconciliation tests may connect only to "
                "receptiai_test."
            )

        cls.base_engine = create_engine(url, pool_size=5, max_overflow=5)
        try:
            with cls.base_engine.begin() as connection:
                database_name = connection.execute(
                    text("SELECT current_database()")
                ).scalar_one()
                if database_name != "receptiai_test":
                    raise RuntimeError(
                        "PostgreSQL server connected to an unexpected database."
                    )
                cls.test_schema = f"receptiai_it_{uuid4().hex}"
                connection.exec_driver_sql(f'CREATE SCHEMA "{cls.test_schema}"')

            cls.engine = create_engine(
                url,
                connect_args={"options": f"-c search_path={cls.test_schema}"},
                pool_size=5,
                max_overflow=5,
            )
            Base.metadata.create_all(
                cls.engine,
                tables=[
                    Business.__table__,
                    Customer.__table__,
                    ConversationSession.__table__,
                    ConversationMessage.__table__,
                    ConversationTurn.__table__,
                    ConversationToolOperation.__table__,
                ],
            )
        except Exception:
            cls.base_engine.dispose()
            engine = getattr(cls, "engine", None)
            if engine is not None:
                engine.dispose()
            raise

    @classmethod
    def tearDownClass(cls):
        engine = getattr(cls, "engine", None)
        if engine is not None:
            with cls.base_engine.begin() as connection:
                connection.exec_driver_sql(
                    f'DROP SCHEMA IF EXISTS "{cls.test_schema}" CASCADE'
                )
            engine.dispose()
        base_engine = getattr(cls, "base_engine", None)
        if base_engine is not None:
            base_engine.dispose()

    def setUp(self):
        self.namespace = uuid4().hex
        self.now = datetime.now(timezone.utc)
        with Session(self.engine) as db:
            business = Business(
                slug=f"recon-pg-{self.namespace}",
                name=f"Reconciliation test {self.namespace[:8]}",
                industry="Testing",
                phone=f"9{self.namespace[:9]}",
                email=f"{self.namespace}@example.test",
            )
            db.add(business)
            db.flush()
            self.business_id = business.id
            conversation, _credential = create_conversation_session(
                db,
                business.id,
                expires_in=timedelta(hours=1),
                channel="website",
                channel_identity=f"identity-{self.namespace}",
                now=self.now,
            )
            self.session_id = conversation.id

    def _failed_turn(self, db, *, failure_code="execution_outcome_unknown"):
        turn = ConversationTurn(
            id=str(uuid4()),
            business_id=self.business_id,
            session_id=self.session_id,
            idempotency_key_hash=uuid4().hex * 2,
            request_hash=uuid4().hex * 2,
            status="failed",
            attempt_count=1,
            fencing_token=7,
            failure_code=failure_code,
            completed_at=self.now,
        )
        db.add(turn)
        db.commit()
        return turn

    def _running_turn(self, db):
        turn = ConversationTurn(
            id=str(uuid4()),
            business_id=self.business_id,
            session_id=self.session_id,
            idempotency_key_hash=uuid4().hex * 2,
            request_hash=uuid4().hex * 2,
            status="running",
            lease_expires_at=self.now + timedelta(minutes=5),
            attempt_count=1,
            fencing_token=3,
            failure_code="execution_started",
        )
        db.add(turn)
        db.commit()
        return turn

    def _operation(
        self,
        db,
        turn,
        *,
        tool_name="find_service_by_name",
        status="uncertain",
        claim_fencing_token=None,
        tool_call_id=None,
    ):
        operation = ConversationToolOperation(
            id=str(uuid4()),
            business_id=self.business_id,
            session_id=self.session_id,
            turn_id=turn.id,
            operation_key=uuid4().hex + uuid4().hex,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            argument_hash=uuid4().hex * 2,
            claim_fencing_token=claim_fencing_token,
            attempt_count=1,
            status=status,
            completed_at=self.now if status in {"succeeded", "failed"} else None,
            error_code=(
                "missing_tool_call_identity" if status == "uncertain" else None
            ),
        )
        db.add(operation)
        db.commit()
        return operation

    def _claim_for(self, turn, fencing_token):
        return ConversationTurnClaim(
            turn_id=turn.id,
            session_id=self.session_id,
            business_id=self.business_id,
            fencing_token=fencing_token,
            attempt_count=turn.attempt_count,
        )

    def test_read_only_uncertain_operation_recovers_on_postgres(self):
        with Session(self.engine) as db:
            turn = self._running_turn(db)
            operation = self._operation(
                db, turn, status="uncertain", claim_fencing_token=1,
            )
            recover_pending_tool_operations(db, self._claim_for(turn, 3))
            db.refresh(operation)
            self.assertEqual(operation.status, "failed")
            self.assertEqual(operation.error_code, "unresolvable_operation")

    def test_mutating_uncertain_operation_stays_protected_on_postgres(self):
        with Session(self.engine) as db:
            turn = self._running_turn(db)
            operation = self._operation(
                db, turn, tool_name="book_appointment",
                status="uncertain", claim_fencing_token=1,
            )
            with self.assertRaises(HTTPException) as raised:
                recover_pending_tool_operations(db, self._claim_for(turn, 3))
            self.assertEqual(raised.exception.status_code, 409)
            db.refresh(operation)
            self.assertEqual(operation.status, "uncertain")
            refreshed = db.get(ConversationTurn, turn.id)
            self.assertEqual(refreshed.status, "failed")
            self.assertEqual(
                refreshed.failure_code, "execution_outcome_unknown"
            )

    def test_resolution_unblocks_session_on_postgres(self):
        with Session(self.engine) as db:
            turn = self._failed_turn(db)
            self._operation(
                db, turn, tool_name="book_appointment",
                status="uncertain", claim_fencing_token=1,
                tool_call_id="pg-call-mut",
            )
            summary = resolve_turn_operation_reconciliation(
                db,
                business_id=self.business_id,
                turn_id=turn.id,
                resolved_by="user:pg-test",
                confirm_no_business_effect=True,
            )
            self.assertEqual(summary["failed"], 1)
            refreshed = db.get(ConversationTurn, turn.id)
            self.assertEqual(
                refreshed.failure_code, "reconciliation_resolved"
            )

            # claim_conversation_turn requires a clean session, matching
            # the orchestrator's rollback-before-claim convention.
            db.rollback()
            claim = claim_conversation_turn(
                db,
                business_id=self.business_id,
                session_id=self.session_id,
                channel="website",
                message="Hello after reconciliation",
                idempotency_key=f"after-{self.namespace}",
                now=self.now,
            )
            self.assertFalse(claim.replayed)

            operations = db.scalars(
                select(ConversationToolOperation).where(
                    ConversationToolOperation.turn_id == turn.id
                )
            ).all()
            self.assertEqual(len(operations), 1)
            self.assertEqual(operations[0].status, "failed")
            self.assertEqual(operations[0].error_code, "manual_resolution")


if __name__ == "__main__":
    unittest.main()
