import hashlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import Session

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
)
from app.services.conversation_turn_service import (
    claim_conversation_turn,
    complete_conversation_turn,
    fail_conversation_turn,
    heartbeat_conversation_turn,
    mark_conversation_turn_execution_started,
)


class ConversationTurnClaimServiceTests(unittest.TestCase):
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
            ],
        )
        self.now = datetime.now(timezone.utc)
        with Session(self.engine) as db:
            db.add_all(
                [
                    Business(
                        id=1,
                        slug="turn-claim-one",
                        name="Turn Claim One",
                        industry="Testing",
                        phone="111",
                        email="one@example.test",
                    ),
                    Business(
                        id=2,
                        slug="turn-claim-two",
                        name="Turn Claim Two",
                        industry="Testing",
                        phone="222",
                        email="two@example.test",
                    ),
                ]
            )
            db.commit()
        self.session_one = self._new_session(1)
        self.session_two = self._new_session(2)

    def tearDown(self):
        self.engine.dispose()

    def _new_session(self, business_id):
        with Session(self.engine) as db:
            session, _credential = create_conversation_session(
                db,
                business_id,
                expires_in=timedelta(hours=1),
                channel="website",
                channel_identity=f"{business_id}-{uuid4().hex}",
                now=self.now,
            )
            return session.id

    def _claim(
        self,
        *,
        business_id=1,
        session_id=None,
        message="Hello",
        key="client-key-one",
        now=None,
    ):
        with Session(self.engine) as db:
            return claim_conversation_turn(
                db,
                business_id=business_id,
                session_id=session_id or self.session_one,
                channel="website",
                message=message,
                idempotency_key=key,
                now=now or self.now,
            )

    def _run_concurrent_claims(self, keys, messages):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "turn-claims.sqlite3"
            engine = create_engine(
                f"sqlite+pysqlite:///{path}",
                connect_args={"check_same_thread": False, "timeout": 10},
            )
            Base.metadata.create_all(
                engine,
                tables=[
                    Business.__table__,
                    Customer.__table__,
                    ConversationSession.__table__,
                    ConversationMessage.__table__,
                    ConversationTurn.__table__,
                    ConversationToolOperation.__table__,
                ],
            )
            with Session(engine) as db:
                business = Business(
                    slug=f"concurrent-{uuid4().hex}",
                    name="Concurrent turn test",
                    industry="Testing",
                    phone="333",
                    email=f"{uuid4().hex}@example.test",
                )
                db.add(business)
                db.flush()
                session, _credential = create_conversation_session(
                    db,
                    business.id,
                    expires_in=timedelta(hours=1),
                    channel="website",
                    channel_identity=uuid4().hex,
                    now=self.now,
                )
                business_id = business.id
                session_id = session.id

            barrier = threading.Barrier(2)

            def worker(index):
                with Session(engine) as db:
                    barrier.wait(timeout=10)
                    try:
                        claim = claim_conversation_turn(
                            db,
                            business_id=business_id,
                            session_id=session_id,
                            channel="website",
                            message=messages[index],
                            idempotency_key=keys[index],
                            now=self.now,
                        )
                        return "claimed", claim, None
                    except HTTPException as exc:
                        return "rejected", None, exc

            try:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    futures = [pool.submit(worker, index) for index in range(2)]
                    outcomes = [future.result(timeout=20) for future in futures]
                self.assertEqual(
                    sum(outcome[0] == "claimed" for outcome in outcomes),
                    1,
                )
                rejected = next(outcome[2] for outcome in outcomes if outcome[0] == "rejected")
                self.assertEqual(rejected.status_code, 409)
                self.assertIn("Retry-After", rejected.headers)
                with Session(engine) as db:
                    turn_count = db.scalar(
                        select(func.count()).select_from(ConversationTurn)
                    )
                    event_count = db.scalar(
                        select(func.count()).select_from(ConversationMessage)
                    )
                self.assertEqual(turn_count, 1)
                self.assertEqual(event_count, 1)
            finally:
                engine.dispose()

    def test_sqlite_concurrent_duplicate_key_has_one_claim(self):
        self._run_concurrent_claims(
            ["same-key", "same-key"],
            ["Hello", "Hello"],
        )

    def test_sqlite_concurrent_distinct_keys_have_one_active_turn(self):
        self._run_concurrent_claims(
            ["key-one", "key-two"],
            ["Hello one", "Hello two"],
        )

    def test_completed_turn_replays_saved_response_without_new_turn(self):
        claim = self._claim()
        with Session(self.engine) as db:
            complete_conversation_turn(
                db,
                claim,
                response="Saved original response",
                now=self.now + timedelta(seconds=1),
            )

        replay = self._claim(now=self.now + timedelta(seconds=2))

        self.assertTrue(replay.replayed)
        self.assertEqual(replay.response, "Saved original response")
        self.assertEqual(replay.turn_id, claim.turn_id)
        with Session(self.engine) as db:
            turns = db.scalars(select(ConversationTurn)).all()
            events = db.scalars(select(ConversationMessage)).all()
        self.assertEqual(len(turns), 1)
        self.assertEqual(len(events), 2)

    def test_same_key_with_different_content_conflicts(self):
        self._claim()

        with self.assertRaises(HTTPException) as raised:
            self._claim(message="Different content")

        self.assertEqual(raised.exception.status_code, 409)

    def test_same_key_is_independent_across_sessions(self):
        another_session_id = self._new_session(1)
        first = self._claim()
        second = self._claim(session_id=another_session_id)

        self.assertNotEqual(first.turn_id, second.turn_id)
        self.assertNotEqual(first.session_id, second.session_id)

    def test_live_turn_conflicts_with_retry_after(self):
        self._claim()

        with self.assertRaises(HTTPException) as raised:
            self._claim(key="different-key")

        self.assertEqual(raised.exception.status_code, 409)
        self.assertIn("Retry-After", raised.exception.headers)

    def test_different_keys_with_same_text_create_distinct_completed_turns(self):
        first = self._claim(key="first-key")
        with Session(self.engine) as db:
            complete_conversation_turn(
                db,
                first,
                response="First response",
                now=self.now + timedelta(seconds=1),
            )
        second = self._claim(key="second-key", now=self.now + timedelta(seconds=2))

        self.assertNotEqual(first.turn_id, second.turn_id)
        with Session(self.engine) as db:
            turns = db.scalars(select(ConversationTurn)).all()
        self.assertEqual(len(turns), 2)

    def test_missing_key_uses_unique_server_key_and_does_not_deduplicate_repeats(self):
        first = self._claim(key=None)
        with Session(self.engine) as db:
            complete_conversation_turn(
                db,
                first,
                response="First response",
                now=self.now + timedelta(seconds=1),
            )
        second = self._claim(key=None, now=self.now + timedelta(seconds=2))

        self.assertNotEqual(first.turn_id, second.turn_id)
        with Session(self.engine) as db:
            turns = db.scalars(select(ConversationTurn)).all()
            stored_hashes = {turn.idempotency_key_hash for turn in turns}
        self.assertEqual(len(stored_hashes), 2)
        self.assertTrue(all(len(value) == 64 for value in stored_hashes))

    def test_same_key_reclaims_safe_expired_turn_with_incremented_fence(self):
        first = self._claim()
        with Session(self.engine) as db:
            turn = db.get(ConversationTurn, first.turn_id)
            turn.lease_expires_at = self.now - timedelta(seconds=1)
            db.commit()

        recovered = self._claim(now=self.now + timedelta(seconds=2))

        self.assertEqual(recovered.turn_id, first.turn_id)
        self.assertEqual(recovered.fencing_token, first.fencing_token + 1)
        self.assertEqual(recovered.attempt_count, first.attempt_count + 1)

    def test_legacy_request_can_reclaim_same_content_before_execution(self):
        first = self._claim(key=None)
        with Session(self.engine) as db:
            turn = db.get(ConversationTurn, first.turn_id)
            turn.lease_expires_at = self.now - timedelta(seconds=1)
            db.commit()

        recovered = self._claim(key=None, now=self.now + timedelta(seconds=2))

        self.assertEqual(recovered.turn_id, first.turn_id)
        self.assertEqual(recovered.fencing_token, first.fencing_token + 1)

    def test_recovery_limit_allows_three_recoveries_then_stops(self):
        current = self._claim()
        for attempt in range(3):
            failure_time = self.now + timedelta(seconds=attempt * 2 + 1)
            with Session(self.engine) as db:
                fail_conversation_turn(
                    db,
                    current,
                    failure_code="safe_to_retry",
                    recoverable=True,
                    now=failure_time,
                )
            current = self._claim(now=failure_time + timedelta(seconds=1))

        self.assertEqual(current.attempt_count, 4)
        self.assertEqual(current.fencing_token, 4)
        with Session(self.engine) as db:
            fail_conversation_turn(
                db,
                current,
                failure_code="safe_to_retry",
                recoverable=True,
                now=self.now + timedelta(seconds=10),
            )

        with self.assertRaises(HTTPException) as raised:
            self._claim(now=self.now + timedelta(seconds=11))

        self.assertEqual(raised.exception.status_code, 409)
        with Session(self.engine) as db:
            turn = db.get(ConversationTurn, current.turn_id)
        self.assertEqual(turn.status, "failed")
        self.assertEqual(turn.failure_code, "recovery_limit_exceeded")

    def test_stale_fence_cannot_heartbeat_or_finalize_after_takeover(self):
        first = self._claim()
        with Session(self.engine) as db:
            fail_conversation_turn(
                db,
                first,
                failure_code="safe_to_retry",
                recoverable=True,
                now=self.now + timedelta(seconds=1),
            )
        recovered = self._claim(now=self.now + timedelta(seconds=2))

        with Session(self.engine) as db:
            self.assertFalse(
                heartbeat_conversation_turn(
                    db,
                    first,
                )
            )
        with Session(self.engine) as db:
            with self.assertRaises(HTTPException) as raised:
                complete_conversation_turn(
                    db,
                    first,
                    response="Stale response",
                    now=self.now + timedelta(seconds=3),
                )
        self.assertEqual(raised.exception.status_code, 409)

        with Session(self.engine) as db:
            complete_conversation_turn(
                db,
                recovered,
                response="Current response",
                now=self.now + timedelta(seconds=4),
            )
            messages = db.scalars(
                select(ConversationMessage).where(
                    ConversationMessage.turn_id == recovered.turn_id,
                    ConversationMessage.sender == "assistant",
                )
            ).all()
        self.assertEqual([message.message for message in messages], ["Current response"])

    def test_owner_heartbeat_extends_lease(self):
        claim = self._claim()

        with Session(self.engine) as db:
            self.assertTrue(heartbeat_conversation_turn(db, claim))
            turn = db.get(ConversationTurn, claim.turn_id)

        lease_expires = turn.lease_expires_at
        if lease_expires.tzinfo is None:
            lease_expires = lease_expires.replace(tzinfo=timezone.utc)
        remaining = lease_expires - datetime.now(timezone.utc)
        self.assertGreater(remaining, timedelta(seconds=85))
        self.assertLessEqual(remaining, timedelta(seconds=90))

    def test_expired_lease_cannot_be_renewed_by_heartbeat(self):
        claim = self._claim()
        with Session(self.engine) as db:
            turn = db.get(ConversationTurn, claim.turn_id)
            turn.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=2)
            expired_at = turn.lease_expires_at
            db.commit()

        with Session(self.engine) as db:
            self.assertFalse(heartbeat_conversation_turn(db, claim))
            turn = db.get(ConversationTurn, claim.turn_id)

        lease_expires = turn.lease_expires_at
        if lease_expires.tzinfo is None:
            lease_expires = lease_expires.replace(tzinfo=timezone.utc)
        self.assertEqual(lease_expires, expired_at)

    def test_expired_execution_started_lease_is_recovered_when_no_operation_is_unresolved(self):
        claim = self._claim()
        with Session(self.engine) as db:
            mark_conversation_turn_execution_started(
                db,
                claim,
                now=self.now + timedelta(seconds=1),
            )
            turn = db.get(ConversationTurn, claim.turn_id)
            turn.lease_expires_at = self.now
            db.commit()

        recovered = self._claim(now=self.now + timedelta(seconds=2))
        self.assertEqual(recovered.turn_id, claim.turn_id)
        self.assertEqual(recovered.attempt_count, 2)
        self.assertEqual(recovered.fencing_token, claim.fencing_token + 1)
        with Session(self.engine) as db:
            turn = db.get(ConversationTurn, claim.turn_id)
            self.assertEqual(turn.status, "running")
            self.assertEqual(turn.failure_code, "not_started")

    def test_expired_uncertain_operation_is_claimed_only_for_reconciliation(self):
        claim = self._claim()
        with Session(self.engine) as db:
            turn = db.get(ConversationTurn, claim.turn_id)
            turn.lease_expires_at = self.now - timedelta(seconds=1)
            db.add(
                ConversationToolOperation(
                    id=str(uuid4()),
                    business_id=turn.business_id,
                    session_id=turn.session_id,
                    turn_id=turn.id,
                    operation_key="booking-call",
                    tool_name="book_appointment",
                    argument_hash="a" * 64,
                    status="uncertain",
                )
            )
            db.commit()

        recovered = self._claim(now=self.now + timedelta(seconds=2))
        self.assertEqual(recovered.fencing_token, claim.fencing_token + 1)

        with Session(self.engine) as db:
            with self.assertRaises(HTTPException) as raised:
                recover_pending_tool_operations(db, recovered)

        self.assertEqual(raised.exception.status_code, 409)
        with Session(self.engine) as db:
            turn = db.get(ConversationTurn, claim.turn_id)
            operation = db.scalar(select(ConversationToolOperation))
        self.assertEqual(turn.failure_code, "execution_outcome_unknown")
        self.assertEqual(operation.status, "uncertain")

    def test_terminal_failure_is_stable_and_not_reexecuted(self):
        claim = self._claim()
        with Session(self.engine) as db:
            mark_conversation_turn_execution_started(
                db,
                claim,
                now=self.now + timedelta(seconds=1),
            )
            fail_conversation_turn(
                db,
                claim,
                failure_code="execution_outcome_unknown",
                recoverable=False,
                now=self.now + timedelta(seconds=2),
            )
            turn = db.get(ConversationTurn, claim.turn_id)
            db.add(
                ConversationToolOperation(
                    id=str(uuid4()),
                    business_id=turn.business_id,
                    session_id=turn.session_id,
                    turn_id=turn.id,
                    operation_key="uncertain-booking",
                    tool_name="book_appointment",
                    argument_hash="a" * 64,
                    status="uncertain",
                )
            )
            db.commit()

        first_claim = self._claim(now=self.now + timedelta(seconds=3))
        with Session(self.engine) as db:
            with self.assertRaises(HTTPException) as first_error:
                recover_pending_tool_operations(db, first_claim)
        second_claim = self._claim(now=self.now + timedelta(seconds=4))
        with Session(self.engine) as db:
            with self.assertRaises(HTTPException) as second_error:
                recover_pending_tool_operations(db, second_claim)
        with self.assertRaises(HTTPException) as new_key_error:
            self._claim(key="new-key", now=self.now + timedelta(seconds=5))

        self.assertEqual(first_error.exception.status_code, 409)
        self.assertEqual(first_error.exception.detail, second_error.exception.detail)
        self.assertEqual(
            first_error.exception.detail,
            (
                "A tool operation remains uncertain and requires manual "
                "reconciliation; it was not retried."
            ),
        )
        self.assertEqual(new_key_error.exception.status_code, 409)
        self.assertEqual(
            new_key_error.exception.detail,
            "A previous turn requires operation reconciliation.",
        )

    def test_cross_business_session_claim_is_rejected(self):
        with self.assertRaises(HTTPException) as raised:
            self._claim(business_id=1, session_id=self.session_two)

        self.assertEqual(raised.exception.status_code, 404)

    def test_idempotency_key_is_stored_only_as_hash(self):
        key = "raw-client-key-that-must-not-be-stored"
        claim = self._claim(key=key)
        with Session(self.engine) as db:
            turn = db.get(ConversationTurn, claim.turn_id)
            event_rows = db.scalars(
                select(ConversationMessage).where(
                    ConversationMessage.turn_id == claim.turn_id
                )
            ).all()

        self.assertEqual(
            turn.idempotency_key_hash,
            hashlib.sha256(key.encode("utf-8")).hexdigest(),
        )
        self.assertNotIn(key, turn.idempotency_key_hash)
        self.assertTrue(all(key not in (row.idempotency_key or "") for row in event_rows))


if __name__ == "__main__":
    unittest.main()
