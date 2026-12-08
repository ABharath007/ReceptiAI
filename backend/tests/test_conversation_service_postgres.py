"""Opt-in PostgreSQL integration tests for the conversation service.

Set RECEPTIAI_POSTGRES_TEST_URL to a PostgreSQL URL whose database is exactly
``receptiai_test``. The tests append uniquely named fixtures and never truncate
or delete existing test data.
"""

import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import os
import threading
import unittest
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.database.base import Base
from app.models.business import Business
from app.models.customer import Customer
from app.models.conversation_message import ConversationMessage
from app.models.conversation_session import ConversationSession
from app.models.conversation_summary import ConversationSummary
from app.models.customer_verification_challenge import CustomerVerificationChallenge
from app.models.customer_verification_rate_limit import CustomerVerificationRateLimit
from app.services.conversation_service import (
    append_conversation_event,
    attach_customer_to_conversation,
    close_conversation_session,
    create_conversation_session,
    resume_conversation_session,
)
from app.services.customer_verification_service import (
    MockOtpDelivery,
    request_customer_otp,
    verify_customer_otp,
)
from tests.conversation_test_utils import as_utc


class ConversationServicePostgreSQLTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raw_url = os.getenv("RECEPTIAI_POSTGRES_TEST_URL")
        if not raw_url:
            raise unittest.SkipTest(
                "Set RECEPTIAI_POSTGRES_TEST_URL to run PostgreSQL integration tests."
            )
        try:
            url = make_url(raw_url)
        except Exception:
            raise RuntimeError("RECEPTIAI_POSTGRES_TEST_URL is not a valid SQLAlchemy URL.") from None

        # Validate the URL before opening any connection. In particular, never
        # connect if a caller accidentally supplies the development database.
        if url.get_backend_name() != "postgresql":
            raise RuntimeError("PostgreSQL integration tests require a PostgreSQL URL.")
        if url.database != "receptiai_test":
            raise RuntimeError(
                "PostgreSQL integration tests may connect only to receptiai_test."
            )

        # Other application modules that consult DATABASE_URL must also see
        # the validated test URL during this test process.
        os.environ["DATABASE_URL"] = raw_url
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
                # A fresh, uniquely named schema isolates each test run from
                # public tables and the existing scratch fixtures. Nothing is
                # dropped or reset, and a prior test schema is never reused.
                cls.test_schema = f"receptiai_it_{uuid4().hex}"
                exists = connection.execute(
                    text(
                        "SELECT EXISTS (SELECT 1 FROM information_schema.schemata "
                        "WHERE schema_name = :schema_name)"
                    ),
                    {"schema_name": cls.test_schema},
                ).scalar_one()
                if exists:
                    raise RuntimeError("Generated PostgreSQL test schema already exists.")
                connection.exec_driver_sql(f'CREATE SCHEMA "{cls.test_schema}"')

            # A dedicated search_path makes unqualified ORM queries and DDL
            # resolve in the isolated schema, including operations performed by
            # service functions through independent Session instances.
            cls.engine = create_engine(
                url,
                connect_args={"options": f"-c search_path={cls.test_schema}"},
                pool_size=5,
                max_overflow=5,
            )
            with cls.engine.connect() as connection:
                database_name, current_schema = connection.execute(
                    text("SELECT current_database(), current_schema()")
                ).one()
                if database_name != "receptiai_test" or current_schema != cls.test_schema:
                    raise RuntimeError(
                        "PostgreSQL integration connection did not resolve to its isolated test schema."
                    )
            Base.metadata.create_all(
                cls.engine,
                tables=[
                    Business.__table__,
                    Customer.__table__,
                    ConversationSession.__table__,
                    ConversationMessage.__table__,
                    ConversationSummary.__table__,
                    CustomerVerificationChallenge.__table__,
                    CustomerVerificationRateLimit.__table__,
                ],
            )
            with cls.engine.connect() as connection:
                actual_tables = set(
                    inspect(connection).get_table_names(schema=cls.test_schema)
                )
                expected_tables = {
                    "businesses",
                    "customers",
                    "conversation_sessions",
                    "conversation_messages",
                    "conversation_summaries",
                    "customer_verification_challenges",
                    "customer_verification_rate_limits",
                }
                if actual_tables != expected_tables:
                    raise RuntimeError(
                        "Isolated PostgreSQL test schema did not initialize as expected."
                    )
        except Exception:
            cls.base_engine.dispose()
            engine = getattr(cls, "engine", None)
            if engine is not None:
                engine.dispose()
            raise

    @classmethod
    def tearDownClass(cls):
        engine = getattr(cls, "base_engine", None)
        if engine is not None:
            engine.dispose()
        isolated_engine = getattr(cls, "engine", None)
        if isolated_engine is not None:
            isolated_engine.dispose()

    def setUp(self):
        # Every test owns uniquely named rows. Existing scratch fixtures and
        # rows from earlier test runs are left untouched.
        self.namespace = uuid4().hex
        self.now = datetime(2026, 12, 8, 6, 0, tzinfo=timezone.utc)
        self.ttl = timedelta(hours=12)
        with Session(self.engine) as db:
            self.business_id = self._new_business(db, "primary")
            self.other_business_id = self._new_business(db, "other")
            self.customer = Customer(
                business_id=self.business_id,
                name="PostgreSQL customer",
                phone=f"1{self.namespace[:9]}",
            )
            self.other_customer = Customer(
                business_id=self.other_business_id,
                name="Other PostgreSQL customer",
                phone=f"2{self.namespace[:9]}",
            )
            db.add_all([self.customer, self.other_customer])
            db.commit()
            db.refresh(self.customer)
            db.refresh(self.other_customer)
            self.customer_id = self.customer.id
            self.other_customer_id = self.other_customer.id

    def _new_business(self, db, suffix):
        business = Business(
            slug=f"pg-it-{self.namespace}-{suffix}",
            name=f"PostgreSQL integration {self.namespace[:8]} {suffix}",
            industry="Testing",
            phone=f"9{self.namespace[:9]}",
            email=f"{self.namespace}-{suffix}@example.test",
        )
        db.add(business)
        db.flush()
        return business.id

    def create_session(self, *, identity=None, customer_id=None, expires_in=None):
        with Session(self.engine) as db:
            return create_conversation_session(
                db,
                self.business_id,
                expires_in=expires_in or self.ttl,
                channel_identity=identity,
                customer_id=customer_id,
                now=self.now,
            )

    def test_anonymous_creation_hashes_credential_and_resumes_only_with_it(self):
        conversation, credential = self.create_session(identity=f"{self.namespace}-visitor")
        self.assertEqual(len(base64.urlsafe_b64decode(credential + "=")), 32)
        self.assertEqual(
            conversation.access_token_hash,
            hashlib.sha256(credential.encode("ascii")).hexdigest(),
        )
        self.assertIsNone(conversation.customer_id)
        self.assertEqual(as_utc(conversation.started_at), self.now)
        self.assertNotIn(credential, repr(conversation))

        with Session(self.engine) as db:
            resumed = resume_conversation_session(
                db,
                business_id=self.business_id,
                channel="web",
                credential=credential,
                now=self.now + timedelta(minutes=2),
            )
            self.assertEqual(resumed.id, conversation.id)
            self.assertEqual(
                as_utc(resumed.last_activity_at), self.now + timedelta(minutes=2)
            )
            for business_id, bad_credential in (
                (self.other_business_id, credential),
                (self.business_id, "invalid-credential"),
            ):
                with self.assertRaises(HTTPException) as raised:
                    resume_conversation_session(
                        db,
                        business_id=business_id,
                        channel="web",
                        credential=bad_credential,
                        now=self.now + timedelta(minutes=3),
                    )
                self.assertEqual(raised.exception.status_code, 404)

    def test_customer_attachment_enforces_business_and_preserves_history(self):
        conversation, _ = self.create_session()
        with Session(self.engine) as db:
            message, created = append_conversation_event(
                db,
                business_id=self.business_id,
                session_id=conversation.id,
                sender="user",
                message="Existing history",
                event_type="user",
                now=self.now + timedelta(seconds=1),
            )
            self.assertTrue(created)
            attached = attach_customer_to_conversation(
                db,
                business_id=self.business_id,
                session_id=conversation.id,
                customer_id=self.customer_id,
                now=self.now + timedelta(seconds=2),
            )
            self.assertEqual(attached.id, conversation.id)
            self.assertEqual(attached.business_id, self.business_id)
            self.assertEqual(attached.customer_id, self.customer_id)
            self.assertEqual(db.get(ConversationMessage, message.id).message, "Existing history")
            with self.assertRaises(HTTPException) as raised:
                attach_customer_to_conversation(
                    db,
                    business_id=self.business_id,
                    session_id=conversation.id,
                    customer_id=self.other_customer_id,
                    now=self.now + timedelta(seconds=3),
                )
            self.assertEqual(raised.exception.status_code, 404)

    def test_structured_events_sequences_and_inbound_idempotency(self):
        conversation, _ = self.create_session()
        instant = self.now + timedelta(seconds=1)
        with Session(self.engine) as db:
            legacy = ConversationMessage(
                session_id=conversation.id,
                sender="legacy-import",
                message="Older event",
                sequence_no=None,
                event_type="legacy_message",
                created_at=instant,
            )
            db.add(legacy)
            db.commit()
            first, created = append_conversation_event(
                db,
                business_id=self.business_id,
                session_id=conversation.id,
                sender="user",
                message="Inbound",
                event_type="user",
                idempotency_key=f"{self.namespace}-inbound",
                now=instant,
            )
            self.assertTrue(created)
            replay, created = append_conversation_event(
                db,
                business_id=self.business_id,
                session_id=conversation.id,
                sender="user",
                message="Inbound",
                event_type="user",
                idempotency_key=f"{self.namespace}-inbound",
                now=instant,
            )
            self.assertFalse(created)
            self.assertEqual(first.id, replay.id)

            tool_call, _ = append_conversation_event(
                db,
                business_id=self.business_id,
                session_id=conversation.id,
                sender="assistant",
                message="",
                event_type="tool_call",
                tool_calls=[{"id": "call-1", "name": "lookup", "args": {"q": 1}}],
                tool_call_id="call-1",
                tool_name="lookup",
                turn_id=self.namespace[:36],
                now=instant,
            )
            result, _ = append_conversation_event(
                db,
                business_id=self.business_id,
                session_id=conversation.id,
                sender="tool",
                message="ok",
                event_type="tool_result",
                event_data={"result": {"open": True}},
                tool_call_id="call-1",
                tool_name="lookup",
                turn_id=self.namespace[:36],
                provider_message_id=f"{self.namespace}-provider",
                now=instant,
            )
            ordered = db.scalars(
                select(ConversationMessage)
                .where(ConversationMessage.session_id == conversation.id)
                .order_by(ConversationMessage.sequence_no)
            ).all()
            self.assertEqual([row.sequence_no for row in ordered], [1, 2, 3, 4])
            self.assertEqual(legacy.sequence_no, 1)
            self.assertEqual(tool_call.sequence_no, 3)
            self.assertEqual(tool_call.tool_calls[0]["id"], "call-1")
            self.assertEqual(result.event_data["result"]["open"], True)

    def test_closed_and_expired_sessions_reject_resume_and_append(self):
        closed, closed_credential = self.create_session()
        with Session(self.engine) as db:
            closed = close_conversation_session(
                db,
                    business_id=self.business_id,
                session_id=closed.id,
                now=self.now + timedelta(minutes=1),
            )
            self.assertEqual(closed.status, "closed")
            self.assertIsNone(closed.access_token_hash)
            self.assertIsNone(closed.active_identity_hash)
            with self.assertRaises(HTTPException):
                resume_conversation_session(
                    db,
                    business_id=self.business_id,
                    channel="web",
                    credential=closed_credential,
                    now=self.now + timedelta(minutes=1),
                )
            with self.assertRaises(HTTPException) as raised:
                append_conversation_event(
                    db,
                    business_id=self.business_id,
                    session_id=closed.id,
                    sender="user",
                    message="No longer active",
                    event_type="user",
                    now=self.now + timedelta(minutes=2),
                )
            self.assertEqual(raised.exception.status_code, 409)

        expiring, expiry_credential = self.create_session(identity=f"{self.namespace}-expiry")
        expiry = self.now + self.ttl
        with Session(self.engine) as db:
            with self.assertRaises(HTTPException) as raised:
                resume_conversation_session(
                    db,
                    business_id=self.business_id,
                    channel="web",
                    credential=expiry_credential,
                    now=expiry,
                )
            self.assertEqual(raised.exception.status_code, 410)
            stored = db.get(ConversationSession, expiring.id)
            self.assertEqual(stored.status, "expired")
            self.assertIsNone(stored.access_token_hash)
            self.assertIsNone(stored.active_identity_hash)

    def test_postgres_concurrent_duplicate_inbound_creates_one_event(self):
        conversation, _ = self.create_session(identity=f"{self.namespace}-duplicate")
        barrier = threading.Barrier(2)

        def append_one(_):
            with Session(self.engine) as db:
                barrier.wait(timeout=10)
                row, created = append_conversation_event(
                    db,
                    business_id=self.business_id,
                    session_id=conversation.id,
                    sender="user",
                    message="Same inbound event",
                    event_type="user",
                    idempotency_key=f"{self.namespace}-same-key",
                    now=self.now + timedelta(seconds=1),
                )
                return row.id, created

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(append_one, range(2)))
        self.assertEqual(sum(created for _, created in results), 1)
        self.assertEqual(results[0][0], results[1][0])

    def test_postgres_concurrent_distinct_events_get_sequences_one_and_two(self):
        conversation, _ = self.create_session(identity=f"{self.namespace}-sequence")
        barrier = threading.Barrier(2)

        def append_one(index):
            with Session(self.engine) as db:
                barrier.wait(timeout=10)
                row, _ = append_conversation_event(
                    db,
                    business_id=self.business_id,
                    session_id=conversation.id,
                    sender="user",
                    message=f"Parallel message {index}",
                    event_type="user",
                    idempotency_key=f"{self.namespace}-parallel-{index}",
                    now=self.now + timedelta(seconds=1),
                )
                return row.sequence_no

        with ThreadPoolExecutor(max_workers=2) as pool:
            sequence_numbers = list(pool.map(append_one, range(2)))
        self.assertEqual(sorted(sequence_numbers), [1, 2])

    def test_postgres_concurrent_same_identity_creates_one_active_session(self):
        barrier = threading.Barrier(2)
        identity = f"{self.namespace}-racing-browser"

        def create_one(_):
            with Session(self.engine) as db:
                barrier.wait(timeout=10)
                try:
                    session, _credential = create_conversation_session(
                        db,
                        self.business_id,
                        expires_in=self.ttl,
                        channel_identity=identity,
                        now=self.now,
                    )
                    return "created", session.id
                except HTTPException as exc:
                    return "rejected", exc.status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(create_one, range(2)))
        self.assertEqual(sum(status == "created" for status, _ in outcomes), 1)
        self.assertEqual(sum(outcome == ("rejected", 409) for outcome in outcomes), 1)
        with Session(self.engine) as db:
            active_count = db.scalar(
                select(func.count())
                .select_from(ConversationSession)
                .where(
                    ConversationSession.business_id == self.business_id,
                    ConversationSession.channel_identity_hash.is_not(None),
                    ConversationSession.status == "active",
                )
            )
        self.assertEqual(active_count, 1)

    def test_postgres_concurrent_otp_verification_consumes_challenge_once(self):
        conversation, _credential = self.create_session(identity=f"{self.namespace}-otp")
        delivery = MockOtpDelivery()
        secret = "postgres-test-secret-longer-than-32-bytes"
        phone = "+15551234567"
        with Session(self.engine) as db:
            request_customer_otp(
                db,
                business_id=self.business_id,
                session_id=conversation.id,
                channel="web",
                phone=phone,
                delivery=delivery,
                secret=secret,
                now=self.now,
            )
        code = delivery.sent[0][1]
        barrier = threading.Barrier(2)

        def verify_one(_):
            with Session(self.engine) as db:
                barrier.wait(timeout=10)
                try:
                    verify_customer_otp(
                        db,
                        business_id=self.business_id,
                        session_id=conversation.id,
                        channel="web",
                        phone=phone,
                        code=code,
                        secret=secret,
                        now=self.now + timedelta(seconds=1),
                    )
                    return "verified"
                except HTTPException:
                    return "rejected"

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(verify_one, range(2)))
        self.assertEqual(outcomes.count("verified"), 1)
        self.assertEqual(outcomes.count("rejected"), 1)


if __name__ == "__main__":
    unittest.main()
