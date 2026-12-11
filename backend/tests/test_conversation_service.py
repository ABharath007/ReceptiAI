import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
import tempfile
import threading
import unittest

from fastapi import HTTPException
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import Session

from app.models.business import Business
from app.models.customer import Customer
from app.models.conversation_message import ConversationMessage
from app.models.conversation_session import ConversationSession
from app.models.conversation_tool_operation import ConversationToolOperation
from app.models.conversation_turn import ConversationTurn
from app.services.conversation_service import (
    add_message,
    append_conversation_event,
    attach_customer_to_conversation,
    close_conversation_session,
    create_conversation_session,
    expire_conversation_session,
    resume_conversation_session,
)
from tests.conversation_test_utils import as_utc


class ConversationServiceTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite+pysqlite:///:memory:", connect_args={"timeout": 10})

        @event.listens_for(self.engine, "connect")
        def enable_foreign_keys(connection, _record):
            cursor = connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        BaseTables = [
            Business.__table__,
            Customer.__table__,
            ConversationSession.__table__,
            ConversationMessage.__table__,
            ConversationTurn.__table__,
            ConversationToolOperation.__table__,
        ]
        Business.metadata.create_all(self.engine, tables=BaseTables)
        with Session(self.engine) as db:
            db.add_all(
                [
                    Business(
                        id=1,
                        slug="clinic-one",
                        name="Clinic One",
                        industry="Health",
                        phone="111",
                        email="one@example.com",
                    ),
                    Business(
                        id=2,
                        slug="clinic-two",
                        name="Clinic Two",
                        industry="Health",
                        phone="222",
                        email="two@example.com",
                    ),
                    Customer(id=11, business_id=1, name="One", phone="100"),
                    Customer(id=22, business_id=2, name="Two", phone="200"),
                ]
            )
            db.commit()
        self.now = datetime(2026, 12, 8, 6, 0, tzinfo=timezone.utc)
        self.ttl = timedelta(hours=12)

    def tearDown(self):
        self.engine.dispose()

    def create(self, *, identity=None, customer_id=None, expires_in=None):
        with Session(self.engine) as db:
            return create_conversation_session(
                db,
                1,
                expires_in=expires_in or self.ttl,
                channel_identity=identity,
                customer_id=customer_id,
                now=self.now,
            )

    def test_anonymous_creation_generates_256_bit_credential_and_stores_hashes_only(self):
        session, credential = self.create(identity="web-visitor-1")
        raw_bytes = base64.urlsafe_b64decode(credential + "=")
        expected_hash = hashlib.sha256(credential.encode("ascii")).hexdigest()
        identity_hash = hashlib.sha256(
            b"receptiai-conversation-identity\x001\x00web\x00web-visitor-1"
        ).hexdigest()

        self.assertEqual(len(raw_bytes), 32)
        self.assertEqual(session.business_id, 1)
        self.assertEqual(session.channel, "web")
        self.assertEqual(session.status, "active")
        self.assertIsNone(session.customer_id)
        self.assertEqual(session.access_token_hash, expected_hash)
        self.assertEqual(session.channel_identity_hash, identity_hash)
        self.assertEqual(session.active_identity_hash, identity_hash)
        self.assertEqual(as_utc(session.started_at), self.now)
        self.assertEqual(as_utc(session.expires_at), self.now + self.ttl)
        self.assertNotIn(credential, repr(session))

    def test_default_web_identity_is_unique_and_duplicate_active_identity_conflicts(self):
        first, _ = self.create(identity="same-browser")
        with self.assertRaises(HTTPException) as raised:
            self.create(identity="same-browser")
        self.assertEqual(raised.exception.status_code, 409)

        with Session(self.engine) as db:
            count = db.scalar(
                select(func.count()).select_from(ConversationSession).where(
                    ConversationSession.business_id == 1,
                    ConversationSession.active_identity_hash == first.active_identity_hash,
                )
            )
        self.assertEqual(count, 1)

    def test_expired_identity_can_be_claimed_by_a_new_session(self):
        old_session, _old_credential = self.create(identity="returning-browser")
        later = self.now + self.ttl
        with Session(self.engine) as db:
            new_session, _new_credential = create_conversation_session(
                db,
                1,
                expires_in=self.ttl,
                channel_identity="returning-browser",
                now=later,
            )
            old = db.get(ConversationSession, old_session.id)
            self.assertNotEqual(old_session.id, new_session.id)
            self.assertEqual(old.status, "expired")
            self.assertIsNone(old.access_token_hash)
            self.assertIsNone(old.active_identity_hash)

    def test_creation_requires_business_and_positive_expiry(self):
        with Session(self.engine) as db:
            with self.assertRaises(HTTPException) as missing_business:
                create_conversation_session(db, 99, expires_in=self.ttl, now=self.now)
            self.assertEqual(missing_business.exception.status_code, 404)
            with self.assertRaises(HTTPException) as invalid_ttl:
                create_conversation_session(
                    db, 1, expires_in=timedelta(0), now=self.now
                )
            self.assertEqual(invalid_ttl.exception.status_code, 422)

    def test_valid_credential_resumes_only_for_matching_business_and_updates_activity(self):
        session, credential = self.create()
        resumed_at = self.now + timedelta(minutes=5)
        with Session(self.engine) as db:
            resumed = resume_conversation_session(
                db,
                business_id=1,
                channel="web",
                credential=credential,
                expires_in=timedelta(hours=24),
                now=resumed_at,
            )
            self.assertEqual(resumed.id, session.id)
            self.assertEqual(
                as_utc(resumed.last_activity_at), resumed_at
            )
            self.assertEqual(
                as_utc(resumed.expires_at),
                resumed_at + timedelta(hours=24),
            )

            with self.assertRaises(HTTPException) as wrong_business:
                resume_conversation_session(
                    db,
                    business_id=2,
                    channel="web",
                    credential=credential,
                    now=resumed_at,
                )
            self.assertEqual(wrong_business.exception.status_code, 404)

            with self.assertRaises(HTTPException) as invalid:
                resume_conversation_session(
                    db,
                    business_id=1,
                    channel="web",
                    credential="not-the-credential",
                    now=resumed_at,
                )
            self.assertEqual(invalid.exception.status_code, 404)
            self.assertNotIn(credential, invalid.exception.detail)

    def test_website_channel_uses_independent_browser_and_session_credentials(self):
        identity = "server-issued-browser-identity"
        with Session(self.engine) as db:
            session, credential = create_conversation_session(
                db,
                1,
                expires_in=self.ttl,
                channel="website",
                channel_identity=identity,
                now=self.now,
            )

        identity_hash = hashlib.sha256(
            f"receptiai-conversation-identity\0{1}\0website\0{identity}".encode()
        ).hexdigest()
        credential_hash = hashlib.sha256(credential.encode("ascii")).hexdigest()
        self.assertEqual(session.channel, "website")
        self.assertEqual(session.channel_identity_hash, identity_hash)
        self.assertEqual(session.access_token_hash, credential_hash)
        self.assertNotEqual(session.channel_identity_hash, session.access_token_hash)

    def test_expired_credential_is_marked_expired_and_cannot_resume_or_append(self):
        session, credential = self.create()
        expired_at = self.now + self.ttl
        with Session(self.engine) as db:
            with self.assertRaises(HTTPException) as raised:
                resume_conversation_session(
                    db,
                    business_id=1,
                    channel="web",
                    credential=credential,
                    now=expired_at,
                )
            self.assertEqual(raised.exception.status_code, 410)
            stored = db.get(ConversationSession, session.id)
            self.assertEqual(stored.status, "expired")
            self.assertIsNone(stored.access_token_hash)
            self.assertIsNone(stored.active_identity_hash)
            self.assertEqual(
                as_utc(stored.last_activity_at), self.now
            )

            with self.assertRaises(HTTPException) as append_error:
                append_conversation_event(
                    db,
                    business_id=1,
                    session_id=session.id,
                    sender="user",
                    message="late",
                    event_type="user",
                    now=expired_at,
                )
            self.assertEqual(append_error.exception.status_code, 409)

    def test_close_and_explicit_expiry_clear_credentials_and_block_appends(self):
        session, credential = self.create(identity="to-close")
        with Session(self.engine) as db:
            closed = close_conversation_session(
                db,
                business_id=1,
                session_id=session.id,
                now=self.now + timedelta(minutes=1),
            )
            self.assertEqual(closed.status, "closed")
            self.assertIsNone(closed.access_token_hash)
            self.assertIsNone(closed.active_identity_hash)
            with self.assertRaises(HTTPException) as resume_closed:
                resume_conversation_session(
                    db,
                    business_id=1,
                    channel="web",
                    credential=credential,
                    now=self.now + timedelta(minutes=1),
                )
            self.assertEqual(resume_closed.exception.status_code, 404)
            with self.assertRaises(HTTPException):
                append_conversation_event(
                    db,
                    business_id=1,
                    session_id=session.id,
                    sender="user",
                    message="closed session",
                    event_type="user",
                    now=self.now + timedelta(minutes=2),
                )

        expiring, _ = self.create(identity="to-expire")
        with Session(self.engine) as db:
            with self.assertRaises(HTTPException) as not_due:
                expire_conversation_session(
                    db,
                    business_id=1,
                    session_id=expiring.id,
                    now=self.now,
                )
            self.assertEqual(not_due.exception.status_code, 409)

            expired = expire_conversation_session(
                db,
                business_id=1,
                session_id=expiring.id,
                now=self.now + self.ttl,
            )
            self.assertEqual(expired.status, "expired")
            self.assertIsNone(expired.access_token_hash)
            self.assertIsNone(expired.active_identity_hash)

    def test_customer_attachment_preserves_session_and_existing_history(self):
        session, _ = self.create()
        with Session(self.engine) as db:
            event_row, created = append_conversation_event(
                db,
                business_id=1,
                session_id=session.id,
                sender="user",
                message="What are your hours?",
                event_type="user",
                now=self.now + timedelta(seconds=1),
            )
            self.assertTrue(created)
            attached = attach_customer_to_conversation(
                db,
                business_id=1,
                session_id=session.id,
                customer_id=11,
                now=self.now + timedelta(seconds=2),
            )
            self.assertEqual(attached.id, session.id)
            self.assertEqual(attached.business_id, 1)
            self.assertEqual(attached.customer_id, 11)
            self.assertEqual(db.get(ConversationMessage, event_row.id).message, "What are your hours?")

            with self.assertRaises(HTTPException) as cross_business:
                attach_customer_to_conversation(
                    db,
                    business_id=1,
                    session_id=session.id,
                    customer_id=22,
                    now=self.now + timedelta(seconds=3),
                )
            self.assertEqual(cross_business.exception.status_code, 404)
            self.assertEqual(db.get(ConversationSession, session.id).business_id, 1)

    def test_events_receive_monotonic_sequences_and_preserve_structured_tool_data(self):
        session, _ = self.create()
        same_timestamp = self.now + timedelta(seconds=1)
        with Session(self.engine) as db:
            legacy = ConversationMessage(
                session_id=session.id,
                sender="legacy-import",
                message="old event with no sequence",
                sequence_no=None,
                event_type="legacy_message",
                created_at=same_timestamp,
            )
            db.add(legacy)
            db.commit()

            created_events = []
            for event_args in (
                {
                    "sender": "assistant",
                    "message": "",
                    "event_type": "tool_call",
                    "tool_calls": [{"id": "call-1", "name": "lookup", "args": {"x": 1}}],
                    "tool_call_id": "call-1",
                    "tool_name": "lookup",
                    "turn_id": "turn-1",
                },
                {
                    "sender": "tool",
                    "message": "ok",
                    "event_type": "tool_result",
                    "event_data": {"result": {"hours": "9-5"}},
                    "tool_call_id": "call-1",
                    "tool_name": "lookup",
                    "turn_id": "turn-1",
                },
                {
                    "sender": "tool",
                    "message": "failure",
                    "event_type": "tool_error",
                    "event_data": {"error": {"code": "unavailable"}},
                    "tool_call_id": "call-2",
                    "tool_name": "lookup",
                    "turn_id": "turn-2",
                },
            ):
                appended, was_created = append_conversation_event(
                    db,
                    business_id=1,
                    session_id=session.id,
                    now=same_timestamp,
                    **event_args,
                )
                self.assertTrue(was_created)
                created_events.append(appended)

            ordered = db.scalars(
                select(ConversationMessage)
                .where(ConversationMessage.session_id == session.id)
                .order_by(ConversationMessage.sequence_no)
            ).all()
            db.refresh(legacy)
            self.assertEqual([item.sequence_no for item in ordered], [1, 2, 3, 4])
            self.assertEqual(legacy.sequence_no, 1)
            self.assertEqual([item.sequence_no for item in created_events], [2, 3, 4])
            self.assertEqual(created_events[0].tool_calls[0]["id"], "call-1")
            self.assertEqual(created_events[1].event_data["result"]["hours"], "9-5")
            self.assertEqual(created_events[2].event_type, "tool_error")

    def test_idempotency_provider_ids_and_distinct_text_events(self):
        session, _ = self.create()
        base = dict(
            business_id=1,
            session_id=session.id,
            sender="user",
            message="same text",
            event_type="user",
            now=self.now + timedelta(seconds=1),
        )
        with Session(self.engine) as db:
            first, created = append_conversation_event(
                db, **base, idempotency_key="inbound-1"
            )
            self.assertTrue(created)
            replay, created = append_conversation_event(
                db, **base, idempotency_key="inbound-1"
            )
            self.assertFalse(created)
            self.assertEqual(first.id, replay.id)

            provider_event, created = append_conversation_event(
                db, **base, provider_message_id="provider-1"
            )
            self.assertTrue(created)
            replay, created = append_conversation_event(
                db, **base, provider_message_id="provider-1"
            )
            self.assertFalse(created)
            self.assertEqual(provider_event.id, replay.id)

            different_event, created = append_conversation_event(
                db, **base, idempotency_key="inbound-2"
            )
            self.assertTrue(created)
            self.assertNotEqual(first.id, different_event.id)

            with self.assertRaises(HTTPException) as mismatch:
                append_conversation_event(
                    db,
                    **{**base, "message": "changed body"},
                    idempotency_key="inbound-1",
                )
            self.assertEqual(mismatch.exception.status_code, 409)

    def test_sqlite_concurrent_duplicate_requests_create_one_message(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "concurrent.sqlite3"
            engine = create_engine(
                f"sqlite+pysqlite:///{db_path.as_posix()}",
                connect_args={"timeout": 10},
            )

            @event.listens_for(engine, "connect")
            def enable_thread_foreign_keys(connection, _record):
                cursor = connection.cursor()
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.close()

            Business.metadata.create_all(engine, tables=[
                Business.__table__, Customer.__table__,
                ConversationSession.__table__, ConversationMessage.__table__,
                ConversationTurn.__table__, ConversationToolOperation.__table__,
            ])
            with Session(engine) as db:
                db.add(Business(
                    id=1, slug="clinic", name="Clinic", industry="Health",
                    phone="111", email="clinic@example.com",
                ))
                db.commit()
                session, _ = create_conversation_session(
                    db, 1, expires_in=self.ttl, now=self.now,
                )
                session_id = session.id

            barrier = threading.Barrier(2)

            def append_from_separate_session():
                with Session(engine) as db:
                    barrier.wait(timeout=5)
                    event_row, created = append_conversation_event(
                        db,
                        business_id=1,
                        session_id=session_id,
                        sender="user",
                        message="one inbound",
                        event_type="user",
                        idempotency_key="concurrent-inbound",
                        now=self.now + timedelta(seconds=1),
                    )
                    return event_row.id, created

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda _index: append_from_separate_session(), range(2)))

            self.assertEqual(sum(1 for _message_id, created in results if created), 1)
            self.assertEqual(results[0][0], results[1][0])
            with Session(engine) as db:
                self.assertEqual(
                    db.scalar(
                        select(func.count()).select_from(ConversationMessage).where(
                            ConversationMessage.session_id == session_id
                        )
                    ),
                    1,
                )
            engine.dispose()

    def test_sqlite_concurrent_creation_keeps_one_active_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "concurrent-create.sqlite3"
            engine = create_engine(
                f"sqlite+pysqlite:///{db_path.as_posix()}",
                connect_args={"timeout": 10},
            )
            Business.metadata.create_all(engine, tables=[Business.__table__, ConversationSession.__table__])
            with Session(engine) as db:
                db.add(Business(
                    id=1, slug="clinic", name="Clinic", industry="Health",
                    phone="111", email="clinic@example.com",
                ))
                db.commit()

            barrier = threading.Barrier(2)

            def create_from_separate_session():
                with Session(engine) as db:
                    barrier.wait(timeout=5)
                    try:
                        created, _credential = create_conversation_session(
                            db,
                            1,
                            expires_in=self.ttl,
                            channel_identity="same-browser",
                            now=self.now,
                        )
                        return ("created", created.id)
                    except HTTPException as exc:
                        return ("rejected", exc.status_code)

            try:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    results = list(
                        pool.map(lambda _index: create_from_separate_session(), range(2))
                    )
                self.assertEqual(sum(result[0] == "created" for result in results), 1)
                self.assertEqual(sum(result == ("rejected", 409) for result in results), 1)
                with Session(engine) as db:
                    active_count = db.scalar(
                        select(func.count()).select_from(ConversationSession).where(
                            ConversationSession.business_id == 1,
                            ConversationSession.channel == "web",
                            ConversationSession.status == "active",
                        )
                    )
                self.assertEqual(active_count, 1)
            finally:
                engine.dispose()


if __name__ == "__main__":
    unittest.main()
