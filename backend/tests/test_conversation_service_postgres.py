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
from app.models.conversation_tool_operation import ConversationToolOperation
from app.models.conversation_turn import ConversationTurn
from app.models.customer_memory import CustomerMemory
from app.models.customer_verification_challenge import CustomerVerificationChallenge
from app.models.customer_verification_rate_limit import CustomerVerificationRateLimit
from app.models.customer_verification_transaction import CustomerVerificationTransaction
from app.services.conversation_service import (
    WEBSITE_CHANNEL,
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
    verified_phone_digest,
)
from app.services.customer_verification_widget_service import (
    complete_widget_verification,
    start_widget_verification,
)
from app.services.customer_memory_service import (
    get_customer_memory,
    upsert_customer_memory,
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
                    ConversationTurn.__table__,
                    ConversationToolOperation.__table__,
                    ConversationSummary.__table__,
                    CustomerMemory.__table__,
                    CustomerVerificationChallenge.__table__,
                    CustomerVerificationRateLimit.__table__,
                    CustomerVerificationTransaction.__table__,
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
                    "conversation_turns",
                    "conversation_tool_operations",
                    "conversation_summaries",
                    "customer_memories",
                    "customer_verification_challenges",
                    "customer_verification_rate_limits",
                    "customer_verification_transactions",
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

    def test_postgres_concurrent_website_identity_creates_one_active_session(self):
        barrier = threading.Barrier(2)
        identity = f"{self.namespace}-racing-website-browser"

        def create_one(_):
            with Session(self.engine) as db:
                barrier.wait(timeout=10)
                try:
                    session, _credential = create_conversation_session(
                        db,
                        self.business_id,
                        expires_in=self.ttl,
                        channel=WEBSITE_CHANNEL,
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
                    ConversationSession.channel == WEBSITE_CHANNEL,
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

    def test_postgres_concurrent_widget_transactions_cannot_bind_different_phones(self):
        conversation, _credential = self.create_session(identity=f"{self.namespace}-widget")
        secret = "postgres-widget-test-secret-at-least-32-bytes"
        phone_a = f"+1{int(self.namespace[:9], 16):010d}"
        phone_b = f"+1{int(self.namespace[9:18], 16):010d}"
        self.assertNotEqual(phone_a, phone_b)

        with Session(self.engine) as db:
            transaction_a, _ = start_widget_verification(
                db,
                business_id=self.business_id,
                session_id=conversation.id,
                channel="web",
                phone=phone_a,
                secret=secret,
                client=object(),
                now=self.now,
            )

        entered_a = threading.Event()
        entered_b = threading.Event()
        release_providers = threading.Event()

        class BlockingClient:
            def __init__(self, phone, entered):
                self.phone = phone
                self.entered = entered

            def verify_access_token(self, _access_token):
                self.entered.set()
                if not release_providers.wait(timeout=15):
                    raise RuntimeError("Mock provider release timed out")
                return self.phone

        def complete(transaction_id, client):
            with Session(self.engine) as db:
                try:
                    complete_widget_verification(
                        db,
                        business_id=self.business_id,
                        session_id=conversation.id,
                        channel="web",
                        transaction_id=transaction_id,
                        access_token="mock-token",
                        client=client,
                        secret=secret,
                        now=self.now + timedelta(seconds=1),
                    )
                    return "verified"
                except HTTPException:
                    return "rejected"

        client_a = BlockingClient(phone_a, entered_a)
        with ThreadPoolExecutor(max_workers=2) as pool:
            future_a = pool.submit(complete, transaction_a, client_a)
            self.assertTrue(entered_a.wait(timeout=10))

            # The first transaction has already been claimed as verifying, so
            # a new start must leave it alone and create another pending txn.
            with Session(self.engine) as db:
                transaction_b, _ = start_widget_verification(
                    db,
                    business_id=self.business_id,
                    session_id=conversation.id,
                    channel="web",
                    phone=phone_b,
                    secret=secret,
                    client=object(),
                    now=self.now + timedelta(seconds=1),
                )

            client_b = BlockingClient(phone_b, entered_b)
            future_b = pool.submit(complete, transaction_b, client_b)
            self.assertTrue(entered_b.wait(timeout=10))
            release_providers.set()
            outcomes = [future_a.result(timeout=15), future_b.result(timeout=15)]

        self.assertEqual(outcomes.count("verified"), 1)
        self.assertEqual(outcomes.count("rejected"), 1)
        with Session(self.engine) as db:
            stored_session = db.get(ConversationSession, conversation.id)
            self.assertIn(
                stored_session.verified_phone_hash,
                {
                    verified_phone_digest(
                        self.business_id, "web", phone_a, secret=secret
                    ),
                    verified_phone_digest(
                        self.business_id, "web", phone_b, secret=secret
                    ),
                },
            )
            self.assertIsNotNone(stored_session.customer_verified_at)

    def test_postgres_concurrent_widget_claims_call_provider_once(self):
        conversation, _credential = self.create_session(identity=f"{self.namespace}-widget-replay")
        secret = "postgres-widget-test-secret-at-least-32-bytes"
        phone = f"+1{int(self.namespace[:9], 16):010d}"
        with Session(self.engine) as db:
            transaction_id, _ = start_widget_verification(
                db,
                business_id=self.business_id,
                session_id=conversation.id,
                channel="web",
                phone=phone,
                secret=secret,
                client=object(),
                now=self.now,
            )

        provider_entered = threading.Event()
        release_provider = threading.Event()
        provider_calls = []
        calls_lock = threading.Lock()

        class BlockingClient:
            def verify_access_token(self, _access_token):
                with calls_lock:
                    provider_calls.append(True)
                provider_entered.set()
                if not release_provider.wait(timeout=15):
                    raise RuntimeError("Mock provider release timed out")
                return phone

        def complete():
            with Session(self.engine) as db:
                try:
                    complete_widget_verification(
                        db,
                        business_id=self.business_id,
                        session_id=conversation.id,
                        channel="web",
                        transaction_id=transaction_id,
                        access_token="mock-token",
                        client=BlockingClient(),
                        secret=secret,
                        now=self.now + timedelta(seconds=1),
                    )
                    return "verified"
                except HTTPException:
                    return "rejected"

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(complete)
            self.assertTrue(provider_entered.wait(timeout=10))
            second = pool.submit(complete)
            self.assertEqual(second.result(timeout=10), "rejected")
            release_provider.set()
            self.assertEqual(first.result(timeout=15), "verified")

        self.assertEqual(len(provider_calls), 1)

    def test_postgres_concurrent_widget_transactions_for_same_phone_both_bind_consistently(self):
        conversation, _credential = self.create_session(identity=f"{self.namespace}-widget-same-phone")
        secret = "postgres-widget-same-phone-secret-at-least-32-bytes"
        phone = f"+1{int(self.namespace[:9], 16):010d}"
        with Session(self.engine) as db:
            transaction_a, _ = start_widget_verification(
                db, business_id=self.business_id, session_id=conversation.id,
                channel="web", phone=phone, secret=secret, client=object(), now=self.now,
            )

        entered = [threading.Event(), threading.Event()]
        release = threading.Event()

        class BlockingClient:
            def __init__(self, index):
                self.index = index

            def verify_access_token(self, _access_token):
                entered[self.index].set()
                if not release.wait(timeout=15):
                    raise RuntimeError("Mock provider release timed out")
                return phone

        def complete(transaction_id, client, instant):
            with Session(self.engine) as db:
                try:
                    complete_widget_verification(
                        db, business_id=self.business_id, session_id=conversation.id,
                        channel="web", transaction_id=transaction_id,
                        access_token="mock-token", client=client, secret=secret, now=instant,
                    )
                    return "verified"
                except HTTPException:
                    return "rejected"

        with ThreadPoolExecutor(max_workers=2) as pool:
            future_a = pool.submit(
                complete, transaction_a, BlockingClient(0), self.now + timedelta(seconds=2)
            )
            self.assertTrue(entered[0].wait(timeout=10))
            with Session(self.engine) as db:
                transaction_b, _ = start_widget_verification(
                    db, business_id=self.business_id, session_id=conversation.id,
                    channel="web", phone=phone, secret=secret, client=object(),
                    now=self.now + timedelta(seconds=61),
                )
            future_b = pool.submit(
                complete, transaction_b, BlockingClient(1), self.now + timedelta(seconds=62)
            )
            self.assertTrue(entered[1].wait(timeout=10))
            release.set()
            outcomes = [future_a.result(timeout=15), future_b.result(timeout=15)]

        self.assertEqual(outcomes, ["verified", "verified"])
        with Session(self.engine) as db:
            stored_session = db.get(ConversationSession, conversation.id)
            self.assertEqual(
                stored_session.verified_phone_hash,
                verified_phone_digest(self.business_id, "web", phone, secret=secret),
            )
            rows = db.scalars(select(CustomerVerificationTransaction).where(
                CustomerVerificationTransaction.session_id == conversation.id
            )).all()
            self.assertEqual(len(rows), 2)
            self.assertTrue(all(row.status == "consumed" for row in rows))

    def test_postgres_customer_reassignment_during_widget_verification_blocks_binding(self):
        conversation, _credential = self.create_session(identity=f"{self.namespace}-widget-reassign")
        secret = "postgres-widget-reassign-secret-at-least-32-bytes"
        phone = f"+1{int(self.namespace[:9], 16):010d}"
        with Session(self.engine) as db:
            transaction_id, _ = start_widget_verification(
                db, business_id=self.business_id, session_id=conversation.id,
                channel="web", phone=phone, secret=secret, client=object(), now=self.now,
            )

        provider_entered = threading.Event()
        release_provider = threading.Event()

        class BlockingClient:
            def verify_access_token(self, _access_token):
                provider_entered.set()
                if not release_provider.wait(timeout=15):
                    raise RuntimeError("Mock provider release timed out")
                return phone

        def complete():
            with Session(self.engine) as db:
                try:
                    complete_widget_verification(
                        db, business_id=self.business_id, session_id=conversation.id,
                        channel="web", transaction_id=transaction_id,
                        access_token="mock-token", client=BlockingClient(),
                        secret=secret, now=self.now + timedelta(seconds=1),
                    )
                    return "verified"
                except HTTPException:
                    return "rejected"

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(complete)
            self.assertTrue(provider_entered.wait(timeout=10))
            with Session(self.engine) as db:
                attach_customer_to_conversation(
                    db, business_id=self.business_id, session_id=conversation.id,
                    customer_id=self.customer_id, now=self.now + timedelta(seconds=1),
                )
            release_provider.set()
            self.assertEqual(future.result(timeout=15), "rejected")

        with Session(self.engine) as db:
            stored_session = db.get(ConversationSession, conversation.id)
            stored_transaction = db.scalar(select(CustomerVerificationTransaction).where(
                CustomerVerificationTransaction.transaction_id_hash == hashlib.sha256(
                    transaction_id.encode("utf-8")
                ).hexdigest()
            ))
            self.assertEqual(stored_session.customer_id, self.customer_id)
            self.assertIsNone(stored_session.customer_verified_at)
            self.assertEqual(stored_transaction.status, "failed")

    def test_postgres_concurrent_widget_starts_leave_one_pending_transaction(self):
        conversation, _credential = self.create_session(identity=f"{self.namespace}-widget-starts")
        secret = "postgres-widget-test-secret-at-least-32-bytes"
        phone_a = f"+1{int(self.namespace[:9], 16):010d}"
        phone_b = f"+1{int(self.namespace[9:18], 16):010d}"
        barrier = threading.Barrier(2)

        def start(phone):
            with Session(self.engine) as db:
                barrier.wait(timeout=10)
                return start_widget_verification(
                    db,
                    business_id=self.business_id,
                    session_id=conversation.id,
                    channel="web",
                    phone=phone,
                    secret=secret,
                    client=object(),
                    now=self.now,
                )[0]

        with ThreadPoolExecutor(max_workers=2) as pool:
            transaction_ids = list(pool.map(start, (phone_a, phone_b)))

        with Session(self.engine) as db:
            rows = db.scalars(
                select(CustomerVerificationTransaction).where(
                    CustomerVerificationTransaction.session_id == conversation.id
                )
            ).all()
        self.assertEqual(len(rows), 2)
        self.assertEqual(sum(row.status == "pending" for row in rows), 1)
        self.assertEqual(sum(row.status == "superseded" for row in rows), 1)

    def test_postgres_customer_memory_is_tenant_scoped_and_monotonic(self):
        barrier = threading.Barrier(2)

        def create_memory(summary):
            with Session(self.engine) as db:
                barrier.wait(timeout=10)
                return upsert_customer_memory(
                    db,
                    business_id=self.business_id,
                    customer_id=self.customer_id,
                    summary=summary,
                    preferences={"contact": "email"},
                    through_sequence_no=5,
                )

        with ThreadPoolExecutor(max_workers=2) as pool:
            memories = list(
                pool.map(create_memory, ("First memory.", "Second memory."))
            )

        with Session(self.engine) as db:
            stored = get_customer_memory(
                db,
                business_id=self.business_id,
                customer_id=self.customer_id,
            )
            cross_business = get_customer_memory(
                db,
                business_id=self.other_business_id,
                customer_id=self.customer_id,
            )
            count = db.scalar(
                select(func.count()).select_from(CustomerMemory).where(
                    CustomerMemory.business_id == self.business_id,
                    CustomerMemory.customer_id == self.customer_id,
                )
            )
            stored_version = stored.version
            stored_sequence_no = stored.through_sequence_no
            stored_summary = stored.summary
            stored_preferences = dict(stored.preferences)
            stale = upsert_customer_memory(
                db,
                business_id=self.business_id,
                customer_id=self.customer_id,
                summary="Stale memory.",
                preferences={},
                through_sequence_no=4,
                expected_version=stored_version,
            )
            stale_version = stale.version
            stale_sequence_no = stale.through_sequence_no
            stale_summary = stale.summary
            stale_preferences = dict(stale.preferences)

        self.assertEqual(count, 1)
        self.assertIsNotNone(memories[0])
        self.assertIsNotNone(memories[1])
        self.assertIsNone(cross_business)
        self.assertEqual(stored_sequence_no, 5)
        self.assertEqual(stale_version, stored_version)
        self.assertEqual(stale_sequence_no, stored_sequence_no)
        self.assertEqual(stale_summary, stored_summary)
        self.assertEqual(stale_preferences, stored_preferences)


if __name__ == "__main__":
    unittest.main()
