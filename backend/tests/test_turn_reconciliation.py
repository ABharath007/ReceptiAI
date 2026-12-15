"""Tests for uncertain-operation recovery and manual reconciliation."""

import unittest
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker

from app.ai.history_codec import decode_history
from app.database.base import Base
from app.models.business import Business
from app.models.conversation_message import ConversationMessage
from app.models.conversation_session import ConversationSession
from app.models.conversation_tool_operation import ConversationToolOperation
from app.models.conversation_turn import ConversationTurn
from app.models.appointment import Appointment
from app.models.customer import Customer
from app.models.resource import Resource
from app.models.ticket import Ticket
from app.api.routes.conversation_turn import (
    TurnReconciliationRequest,
    reconcile_conversation_turn,
)
from app.api.dependencies import assert_business_access
from app.models.business_membership import BusinessMembership
from app.models.user import User
from app.services.conversation_service import append_conversation_event
from app.services.conversation_tool_operation_service import (
    _BUSINESS_MUTATING_TOOLS,
    _READ_ONLY_TOOLS,
    recover_pending_tool_operations,
    resolve_turn_operation_reconciliation,
)
from app.services.conversation_turn_service import (
    ConversationTurnClaim,
    claim_conversation_turn,
)


NOW = datetime.now(timezone.utc)


class TurnReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite+pysqlite:///:memory:")

        @event.listens_for(self.engine, "connect")
        def enable_foreign_keys(connection, _record):
            cursor = connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        Base.metadata.create_all(
            self.engine,
            tables=[
                Business.__table__,
                Customer.__table__,
                ConversationSession.__table__,
                ConversationMessage.__table__,
                ConversationTurn.__table__,
                ConversationToolOperation.__table__,
                Appointment.__table__,
                Resource.__table__,
                Ticket.__table__,
                User.__table__,
                BusinessMembership.__table__,
            ],
        )
        self.session_factory = sessionmaker(
            bind=self.engine, expire_on_commit=False
        )
        with self.session_factory() as db:
            db.add(
                Business(
                    id=1,
                    slug="reconcile-test",
                    name="Reconcile Test",
                    industry="Testing",
                    phone="111",
                    email="reconcile@example.test",
                )
            )
            db.commit()

    def tearDown(self):
        self.engine.dispose()

    def _session(self, db, *, status="active"):
        session = ConversationSession(
            business_id=1,
            channel="website",
            status=status,
            started_at=NOW,
            last_activity_at=NOW,
            expires_at=NOW + timedelta(hours=1),
        )
        db.add(session)
        db.commit()
        db.refresh(session)
        return session

    def _turn(self, db, session_id, *, status="failed", failure_code="execution_outcome_unknown", fencing_token=1, lease=True):
        turn = ConversationTurn(
            id=str(uuid.uuid4()),
            business_id=1,
            session_id=session_id,
            idempotency_key_hash="a" * 64,
            request_hash="b" * 64,
            status=status,
            lease_expires_at=(
                NOW + timedelta(minutes=5) if lease and status == "running" else None
            ),
            attempt_count=1,
            fencing_token=fencing_token,
            failure_code=failure_code,
            completed_at=NOW if status in {"completed", "failed"} else None,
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
        claim_fencing_token=1,
        tool_call_id=None,
        tool_call_refs=None,
        canonical_request=None,
        result_entity_type=None,
        result_entity_id=None,
    ):
        operation = ConversationToolOperation(
            id=str(uuid.uuid4()),
            business_id=1,
            session_id=turn.session_id,
            turn_id=turn.id,
            operation_key=uuid.uuid4().hex + uuid.uuid4().hex,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            argument_hash="c" * 64,
            claim_fencing_token=claim_fencing_token,
            attempt_count=1,
            status=status,
            completed_at=NOW if status in {"succeeded", "failed"} else None,
            error_code="missing_tool_call_identity" if status == "uncertain" else None,
            result_entity_type=result_entity_type,
            result_entity_id=result_entity_id,
            canonical_request=canonical_request,
            tool_call_refs=tool_call_refs,
        )
        db.add(operation)
        db.commit()
        return operation

    def _claim(self, turn, fencing_token=2):
        return ConversationTurnClaim(
            turn_id=turn.id,
            session_id=turn.session_id,
            business_id=1,
            fencing_token=fencing_token,
            attempt_count=2,
        )

    def _events(self, db, session_id, turn_id=None):
        query = select(ConversationMessage).where(
            ConversationMessage.session_id == session_id
        )
        if turn_id is not None:
            query = query.where(ConversationMessage.turn_id == turn_id)
        return db.scalars(query.order_by(ConversationMessage.id)).all()

    # ---------------------------------------------------------
    # Recovery: read-only operations cannot wedge a session
    # ---------------------------------------------------------

    def test_read_only_uncertain_without_call_identity_resolves_safely(self):
        with self.session_factory() as db:
            session = self._session(db)
            turn = self._turn(
                db, session.id, status="running",
                failure_code="execution_started", fencing_token=2,
            )
            operation = self._operation(
                db, turn, status="uncertain", claim_fencing_token=1,
            )
            claim = self._claim(turn)

            recover_pending_tool_operations(db, claim)

            db.refresh(operation)
            self.assertEqual(operation.status, "failed")
            self.assertEqual(operation.error_code, "unresolvable_operation")

    def test_mutating_uncertain_without_call_identity_stays_protected(self):
        with self.session_factory() as db:
            session = self._session(db)
            turn = self._turn(
                db, session.id, status="running",
                failure_code="execution_started", fencing_token=2,
            )
            operation = self._operation(
                db, turn, tool_name="book_appointment",
                status="uncertain", claim_fencing_token=1,
            )
            claim = self._claim(turn)

            with self.assertRaises(HTTPException):
                recover_pending_tool_operations(db, claim)

            db.refresh(operation)
            self.assertEqual(operation.status, "uncertain")
            refreshed_turn = db.get(ConversationTurn, turn.id)
            self.assertEqual(refreshed_turn.status, "failed")
            self.assertEqual(
                refreshed_turn.failure_code, "execution_outcome_unknown"
            )

    def test_read_only_uncertain_with_call_ids_appends_error_event(self):
        with self.session_factory() as db:
            session = self._session(db)
            turn = self._turn(
                db, session.id, status="running",
                failure_code="execution_started", fencing_token=2,
            )
            operation = self._operation(
                db, turn, status="uncertain", claim_fencing_token=1,
                tool_call_id="call-ro-1",
            )
            claim = self._claim(turn)

            recover_pending_tool_operations(db, claim)

            db.refresh(operation)
            self.assertEqual(operation.status, "failed")
            events = [
                e for e in self._events(db, session.id, turn.id)
                if e.event_type == "tool_error"
            ]
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].tool_call_id, "call-ro-1")
            self.assertEqual(events[0].tool_name, "find_service_by_name")

    # ---------------------------------------------------------
    # Manual reconciliation
    # ---------------------------------------------------------

    def _wedge_turn(self, db, session):
        turn = self._turn(db, session.id)
        pending = self._operation(
            db, turn, status="pending", claim_fencing_token=1,
            tool_call_id="call-pending",
        )
        read_only = self._operation(
            db, turn, status="uncertain", claim_fencing_token=1,
            tool_call_id="call-ro",
        )
        mutating = self._operation(
            db, turn, tool_name="book_appointment",
            status="uncertain", claim_fencing_token=1,
            tool_call_id="call-mut",
            canonical_request=None,
        )
        # Durable tool-call events for the operations above.
        append_conversation_event(
            db,
            business_id=1,
            session_id=session.id,
            sender="assistant",
            message="",
            event_type="tool_call",
            tool_calls=[
                {"id": "call-pending", "name": "find_service_by_name", "args": {}, "type": "tool_call"},
                {"id": "call-ro", "name": "find_service_by_name", "args": {}, "type": "tool_call"},
                {"id": "call-mut", "name": "book_appointment", "args": {}, "type": "tool_call"},
            ],
            turn_id=turn.id,
            idempotency_key=f"turn:{turn.id}:tool-calls:ops",
        )
        # Orphaned tool call with no operation at all.
        append_conversation_event(
            db,
            business_id=1,
            session_id=session.id,
            sender="assistant",
            message="",
            event_type="tool_call",
            tool_calls=[{"id": "call-orphan", "name": "find_service_by_name", "args": {}, "type": "tool_call"}],
            turn_id=turn.id,
            idempotency_key=f"turn:{turn.id}:tool-calls:orphan",
        )
        db.commit()
        return turn, pending, read_only, mutating

    def test_resolution_requires_attestation_for_mutating_ops(self):
        with self.session_factory() as db:
            session = self._session(db)
            turn, pending, read_only, mutating = self._wedge_turn(db, session)

            with self.assertRaises(HTTPException) as raised:
                resolve_turn_operation_reconciliation(
                    db,
                    business_id=1,
                    turn_id=turn.id,
                    resolved_by="user:7",
                )

            self.assertEqual(raised.exception.status_code, 422)
            for operation in (pending, read_only, mutating):
                db.refresh(operation)
            self.assertEqual(pending.status, "pending")
            self.assertEqual(read_only.status, "uncertain")
            self.assertEqual(mutating.status, "uncertain")
            self.assertEqual(
                db.get(ConversationTurn, turn.id).failure_code,
                "execution_outcome_unknown",
            )

    def test_resolution_fails_ops_closes_orphans_and_unblocks_session(self):
        with self.session_factory() as db:
            session = self._session(db)
            turn, pending, read_only, mutating = self._wedge_turn(db, session)

            summary = resolve_turn_operation_reconciliation(
                db,
                business_id=1,
                turn_id=turn.id,
                resolved_by="user:7",
                confirm_no_business_effect=True,
            )

            self.assertEqual(summary["failed"], 3)
            self.assertEqual(summary["orphaned_calls_closed"], 1)
            for operation in (pending, read_only, mutating):
                db.refresh(operation)
                self.assertEqual(operation.status, "failed")
            self.assertEqual(pending.error_code, "not_committed_before_recovery")
            self.assertEqual(read_only.error_code, "unresolvable_operation")
            self.assertEqual(mutating.error_code, "manual_resolution")

            refreshed_turn = db.get(ConversationTurn, turn.id)
            self.assertEqual(refreshed_turn.status, "failed")
            self.assertEqual(
                refreshed_turn.failure_code, "reconciliation_resolved"
            )

            # History must decode cleanly (no unanswered tool calls).
            events = self._events(db, session.id)
            decode_history(events)

            # Audit trail: manual resolution recorded resolver identity.
            manual_events = [
                e for e in events
                if e.event_type == "tool_error"
                and e.tool_call_id == "call-mut"
            ]
            self.assertTrue(manual_events)
            self.assertEqual(
                manual_events[0].event_data["resolution"]["actor"], "user:7"
            )
            self.assertEqual(
                manual_events[0].event_data["resolution"]["basis"],
                "manual_confirmed_no_business_effect",
            )

            # A resolved historical failure must not block new turns.
            claim = claim_conversation_turn(
                db,
                business_id=1,
                session_id=session.id,
                channel="website",
                message="Hello again",
                idempotency_key="after-resolution",
                now=NOW,
            )
            self.assertFalse(claim.replayed)

    def test_resolution_is_idempotent(self):
        with self.session_factory() as db:
            session = self._session(db)
            turn, *_ = self._wedge_turn(db, session)
            resolve_turn_operation_reconciliation(
                db,
                business_id=1,
                turn_id=turn.id,
                resolved_by="user:7",
                confirm_no_business_effect=True,
            )
            second = resolve_turn_operation_reconciliation(
                db,
                business_id=1,
                turn_id=turn.id,
                resolved_by="user:8",
            )
            self.assertTrue(second["already_resolved"])

    def test_resolution_rejects_non_wedged_turns(self):
        with self.session_factory() as db:
            session = self._session(db)
            turn = self._turn(
                db, session.id, status="completed", failure_code=None
            )
            with self.assertRaises(HTTPException) as raised:
                resolve_turn_operation_reconciliation(
                    db,
                    business_id=1,
                    turn_id=turn.id,
                    resolved_by="user:7",
                )
            self.assertEqual(raised.exception.status_code, 409)

    def test_unknown_tool_defaults_to_protected_mutating_path(self):
        with self.session_factory() as db:
            session = self._session(db)
            turn = self._turn(
                db, session.id, status="running",
                failure_code="execution_started", fencing_token=2,
            )
            operation = self._operation(
                db, turn, tool_name="future_unlisted_tool",
                status="uncertain", claim_fencing_token=1,
            )
            claim = self._claim(turn)

            with self.assertRaises(HTTPException):
                recover_pending_tool_operations(db, claim)

            db.refresh(operation)
            self.assertEqual(operation.status, "uncertain")
            refreshed_turn = db.get(ConversationTurn, turn.id)
            self.assertEqual(
                refreshed_turn.failure_code, "execution_outcome_unknown"
            )

    def test_every_registered_tool_has_exactly_one_classification(self):
        from app.ai.graph import tools

        registered = {tool.name for tool in tools}
        mutating = set(_BUSINESS_MUTATING_TOOLS)
        read_only = set(_READ_ONLY_TOOLS)
        self.assertTrue(registered, "Tool registry must not be empty")
        self.assertFalse(
            mutating & read_only,
            "A tool cannot be both mutating and read-only",
        )
        self.assertEqual(
            registered,
            mutating | read_only,
            "Every registered tool must be classified as mutating or "
            "read-only; unclassified tools must fail this test.",
        )

    def test_reconciled_mutating_operation_marks_succeeded(self):
        with self.session_factory() as db:
            session = self._session(db)
            turn = self._turn(
                db, session.id, status="running",
                failure_code="execution_started", fencing_token=1,
            )
            customer = Customer(
                business_id=1,
                name="Reconcile Customer",
                phone="+15550000001",
            )
            db.add(customer)
            db.flush()
            db.add(
                Ticket(
                    id=7,
                    business_id=1,
                    customer_id=customer.id,
                    appointment_id=None,
                    subject="Issue",
                    description="Desc",
                    status="CLOSED",
                    priority="MEDIUM",
                )
            )
            db.commit()
            operation = self._operation(
                db, turn, tool_name="close_ticket",
                status="uncertain", claim_fencing_token=None,
                tool_call_id="call-close",
                canonical_request={
                    "version": 1,
                    "request": {
                        "args": {"ticket_id": 7},
                        "expected": {"status": "CLOSED"},
                    },
                },
                result_entity_type="ticket",
                result_entity_id="7",
            )
            claim = self._claim(turn, fencing_token=1)

            recover_pending_tool_operations(db, claim)

            recover_pending_tool_operations(db, claim)

            db.refresh(operation)
            self.assertEqual(operation.status, "succeeded")
            self.assertEqual(operation.result_entity_type, "ticket")
            self.assertEqual(operation.result_entity_id, "7")


    # ---------------------------------------------------------
    # Transaction boundary regressions
    # ---------------------------------------------------------

    def test_resolution_tolerates_autobegun_read_transaction(self):
        with self.session_factory() as db:
            session = self._session(db)
            turn, *_ = self._wedge_turn(db, session)
            # Simulate route-level reads that autobegin a transaction.
            db.scalar(select(ConversationTurn.id).where(ConversationTurn.id == turn.id))

            summary = resolve_turn_operation_reconciliation(
                db,
                business_id=1,
                turn_id=turn.id,
                resolved_by="user:7",
                confirm_no_business_effect=True,
            )

            self.assertEqual(summary["failed"], 3)
            self.assertEqual(
                db.get(ConversationTurn, turn.id).failure_code,
                "reconciliation_resolved",
            )

    def test_recovery_tolerates_autobegun_read_transaction(self):
        with self.session_factory() as db:
            session = self._session(db)
            turn = self._turn(
                db, session.id, status="running",
                failure_code="execution_started", fencing_token=2,
            )
            operation = self._operation(
                db, turn, status="uncertain", claim_fencing_token=1,
            )
            db.scalar(select(ConversationSession.id).where(ConversationSession.id == session.id))

            recover_pending_tool_operations(db, self._claim(turn))

            db.refresh(operation)
            self.assertEqual(operation.status, "failed")

    def test_pending_writes_are_never_discarded_by_boundary(self):
        with self.session_factory() as db:
            session = self._session(db)
            turn, *_ = self._wedge_turn(db, session)
            # An uncommitted write must not be silently rolled back.
            db.add(
                ConversationSession(
                    business_id=1,
                    channel="website",
                    status="active",
                    started_at=NOW,
                    last_activity_at=NOW,
                    expires_at=NOW + timedelta(hours=1),
                )
            )
            with self.assertRaises(Exception):
                resolve_turn_operation_reconciliation(
                    db,
                    business_id=1,
                    turn_id=turn.id,
                    resolved_by="user:7",
                    confirm_no_business_effect=True,
                )
            db.rollback()
            self.assertEqual(
                db.get(ConversationTurn, turn.id).failure_code,
                "execution_outcome_unknown",
            )

    def test_route_level_reconciliation_with_real_auth_reads(self):
        with self.session_factory() as db:
            user = User(email="staff@example.test", password_hash="x" * 60)
            db.add(user)
            db.flush()
            session = self._session(db)
            db.add(BusinessMembership(user_id=user.id, business_id=1))
            turn, *_ = self._wedge_turn(db, session)
            db.commit()

            # Replay the route's exact read pattern on one session:
            # entity lookup + membership check autobegin a transaction.
            routed_turn = db.get(ConversationTurn, turn.id)
            assert_business_access(
                db, user_id=user.id, business_id=routed_turn.business_id
            )

            summary = reconcile_conversation_turn(
                turn_id=routed_turn.id,
                payload=TurnReconciliationRequest(
                    confirm_no_business_effect=True
                ),
                db=db,
                current_user=user,
            )

            self.assertEqual(summary["failed"], 3)
            self.assertEqual(
                db.get(ConversationTurn, turn.id).failure_code,
                "reconciliation_resolved",
            )


if __name__ == "__main__":
    unittest.main()
