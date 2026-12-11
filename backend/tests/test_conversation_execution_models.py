import unittest
from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import create_engine, event
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database.base import Base
from app.models.business import Business
from app.models.conversation_session import ConversationSession
from app.models.conversation_tool_operation import ConversationToolOperation
from app.models.conversation_turn import ConversationTurn
from app.models.conversation_message import ConversationMessage
from app.models.customer import Customer


class ConversationExecutionModelTests(unittest.TestCase):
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
                ConversationTurn.__table__,
                ConversationToolOperation.__table__,
                ConversationMessage.__table__,
            ],
        )
        with Session(self.engine) as db:
            db.add_all(
                [
                    Business(
                        id=1,
                        slug="execution-one",
                        name="Execution One",
                        industry="Testing",
                        phone="111",
                        email="one@example.test",
                    ),
                    Business(
                        id=2,
                        slug="execution-two",
                        name="Execution Two",
                        industry="Testing",
                        phone="222",
                        email="two@example.test",
                    ),
                ]
            )
            db.flush()
            self.session_one = ConversationSession(business_id=1)
            self.session_two = ConversationSession(business_id=2)
            db.add_all([self.session_one, self.session_two])
            db.commit()
            self.session_one_id = self.session_one.id
            self.session_two_id = self.session_two.id

    def tearDown(self):
        self.engine.dispose()

    def _turn(
        self,
        *,
        session_id=None,
        business_id=1,
        turn_id=None,
        idempotency_hash=None,
        request_hash=None,
        status="running",
    ):
        values = {
            "id": turn_id or str(uuid4()),
            "business_id": business_id,
            "session_id": session_id or self.session_one_id,
            "idempotency_key_hash": idempotency_hash or "a" * 64,
            "request_hash": request_hash or "b" * 64,
            "status": status,
        }
        if status in {"completed", "failed"}:
            values["completed_at"] = datetime.now(timezone.utc)
        return ConversationTurn(**values)

    def _operation(
        self,
        turn,
        *,
        operation_key="call-1",
        argument_hash=None,
        status="pending",
        **overrides,
    ):
        values = {
            "id": str(uuid4()),
            "business_id": turn.business_id,
            "session_id": turn.session_id,
            "turn_id": turn.id,
            "operation_key": operation_key,
            "tool_name": "book_appointment",
            "argument_hash": argument_hash or "c" * 64,
            "status": status,
        }
        if status in {"succeeded", "failed"}:
            values["completed_at"] = datetime.now(timezone.utc)
        values.update(overrides)
        return ConversationToolOperation(**values)

    def test_turn_and_operation_persist_linked_tenant_scoped_records(self):
        with Session(self.engine) as db:
            turn = self._turn()
            db.add(turn)
            db.flush()
            operation = self._operation(
                turn,
                status="succeeded",
                result_entity_type="appointment",
                result_entity_id="42",
            )
            db.add(operation)
            db.commit()

            stored_turn = db.get(ConversationTurn, turn.id)
            stored_operation = db.get(ConversationToolOperation, operation.id)
            self.assertEqual(stored_turn.business_id, 1)
            self.assertEqual(stored_turn.session_id, self.session_one_id)
            self.assertEqual(stored_turn.idempotency_key_hash, "a" * 64)
            self.assertEqual(stored_turn.request_hash, "b" * 64)
            self.assertEqual(stored_operation.turn_id, stored_turn.id)
            self.assertEqual(stored_operation.argument_hash, "c" * 64)
            self.assertEqual(stored_operation.result_entity_type, "appointment")
            self.assertEqual(stored_operation.result_entity_id, "42")

    def test_all_supported_turn_and_operation_statuses_are_accepted(self):
        turn_statuses = ("running", "recoverable", "completed", "failed")
        operation_statuses = (
            "pending",
            "running",
            "succeeded",
            "failed",
            "uncertain",
        )
        with Session(self.engine) as db:
            for index, status in enumerate(turn_statuses):
                turn = self._turn(
                    idempotency_hash=f"{index:064x}",
                    status=status,
                )
                db.add(turn)
                db.flush()
                db.add(
                    self._operation(
                        turn,
                        operation_key=f"status-{status}",
                        status=operation_statuses[index],
                    )
                )
            extra_turn = self._turn(
                idempotency_hash=f"{len(turn_statuses):064x}",
            )
            db.add(extra_turn)
            db.flush()
            db.add(
                self._operation(
                    extra_turn,
                    operation_key="status-uncertain",
                    status="uncertain",
                )
            )
            db.commit()

    def test_turn_status_constraint_rejects_unknown_values(self):
        with Session(self.engine) as db:
            db.add(self._turn(status="queued"))
            with self.assertRaises(IntegrityError):
                db.commit()
            db.rollback()

    def test_tool_operation_status_constraint_rejects_unknown_values(self):
        with Session(self.engine) as db:
            turn = self._turn()
            db.add(turn)
            db.flush()
            db.add(self._operation(turn, status="retrying"))
            with self.assertRaises(IntegrityError):
                db.commit()
            db.rollback()

    def test_idempotency_hash_is_unique_per_session_but_not_across_sessions(self):
        with Session(self.engine) as db:
            db.add_all(
                [
                    self._turn(session_id=self.session_one_id),
                    self._turn(session_id=self.session_two_id, business_id=2),
                ]
            )
            db.commit()

            db.add(self._turn(session_id=self.session_one_id))
            with self.assertRaises(IntegrityError):
                db.commit()
            db.rollback()

    def test_turn_requires_business_to_match_session(self):
        with Session(self.engine) as db:
            db.add(
                self._turn(
                    session_id=self.session_two_id,
                    business_id=1,
                )
            )
            with self.assertRaises(IntegrityError):
                db.commit()
            db.rollback()

    def test_operation_requires_matching_turn_business_and_session(self):
        with Session(self.engine) as db:
            turn = self._turn()
            db.add(turn)
            db.flush()
            db.add(
                self._operation(
                    turn,
                    business_id=2,
                    session_id=self.session_two_id,
                )
            )
            with self.assertRaises(IntegrityError):
                db.commit()
            db.rollback()

    def test_operation_key_is_unique_per_turn_and_fingerprint_is_not_raw_payload(self):
        with Session(self.engine) as db:
            turn = self._turn()
            db.add(turn)
            db.flush()
            first = self._operation(
                turn,
                argument_hash="d" * 64,
            )
            db.add(first)
            db.commit()
            self.assertEqual(first.argument_hash, "d" * 64)

            db.add(
                self._operation(
                    turn,
                    argument_hash="e" * 64,
                )
            )
            with self.assertRaises(IntegrityError):
                db.commit()
            db.rollback()

    def test_operation_claim_identity_and_result_event_linkage_are_persisted(self):
        with Session(self.engine) as db:
            turn = self._turn()
            db.add(turn)
            db.flush()
            operation = self._operation(
                turn,
                tool_call_id="provider-call-1",
                claim_fencing_token=3,
                attempt_count=2,
            )
            db.add(operation)
            db.flush()
            event = ConversationMessage(
                session_id=turn.session_id,
                sender="tool",
                message='{"status":"succeeded"}',
                sequence_no=1,
                event_type="tool_result",
                tool_call_id="provider-call-1",
                tool_name="book_appointment",
                turn_id=turn.id,
                tool_operation_id=operation.id,
                idempotency_key=f"turn:{turn.id}:operation:{operation.id}:result",
            )
            db.add(event)
            db.commit()

            stored_operation = db.get(ConversationToolOperation, operation.id)
            stored_event = db.get(ConversationMessage, event.id)
            self.assertEqual(stored_operation.tool_call_id, "provider-call-1")
            self.assertEqual(stored_operation.claim_fencing_token, 3)
            self.assertEqual(stored_operation.attempt_count, 2)
            self.assertEqual(stored_event.tool_operation_id, operation.id)

    def test_hash_and_result_reference_constraints_are_enforced(self):
        with Session(self.engine) as db:
            db.add(self._turn(idempotency_hash="not-a-hash"))
            with self.assertRaises(IntegrityError):
                db.commit()
            db.rollback()

            turn = self._turn()
            db.add(turn)
            db.flush()
            db.add(
                self._operation(
                    turn,
                    result_entity_type="appointment",
                    result_entity_id=None,
                )
            )
            with self.assertRaises(IntegrityError):
                db.commit()
            db.rollback()


if __name__ == "__main__":
    unittest.main()
