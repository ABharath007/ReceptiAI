"""Opt-in PostgreSQL tests for MSG91 Widget transaction guarantees.

Each test creates a new ``receptiai_it_<uuid>`` schema and preserves it.
Set ``RECEPTIAI_POSTGRES_TEST_URL`` to a PostgreSQL URL for ``receptiai_test``.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import os
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.database.base import Base
from app.models.business import Business
from app.models.conversation_session import ConversationSession
from app.models.customer import Customer
from app.models.customer_verification_rate_limit import CustomerVerificationRateLimit
from app.models.customer_verification_transaction import CustomerVerificationTransaction
from app.services.customer_verification_service import verified_phone_digest
from app.services.customer_verification_widget_service import (
    complete_widget_verification,
    start_widget_verification,
)


PHONE_A = "+15551234567"
PHONE_B = "+15550000000"
TEST_SECRET = "postgres-widget-test-secret-at-least-32-bytes"


class CustomerVerificationWidgetPostgreSQLTests(unittest.TestCase):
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
            raise RuntimeError(
                "RECEPTIAI_POSTGRES_TEST_URL is not a valid SQLAlchemy URL."
            ) from None
        if url.get_backend_name() != "postgresql":
            raise RuntimeError("Widget PostgreSQL tests require a PostgreSQL URL.")
        if url.database != "receptiai_test":
            raise RuntimeError(
                "Widget PostgreSQL tests may connect only to receptiai_test."
            )
        if url.drivername != "postgresql+psycopg2":
            raise RuntimeError(
                "Widget PostgreSQL tests require the psycopg2 driver."
            )

        cls.url = url
        cls.base_engine = create_engine(url, pool_size=1, max_overflow=0)
        try:
            with cls.base_engine.connect() as connection:
                cls._verify_connection(connection, "public")
        except Exception:
            cls.base_engine.dispose()
            raise

    @classmethod
    def tearDownClass(cls):
        engine = getattr(cls, "base_engine", None)
        if engine is not None:
            engine.dispose()

    @classmethod
    def _verify_connection(cls, connection, expected_schema):
        database, schema = connection.execute(
            text("SELECT current_database(), current_schema()")
        ).one()
        if database != "receptiai_test" or schema != expected_schema:
            raise RuntimeError(
                "Widget PostgreSQL connection escaped its verified database/schema scope."
            )

    def setUp(self):
        self.test_schema = f"receptiai_it_{uuid4().hex}"
        with self.base_engine.begin() as connection:
            self._verify_connection(connection, "public")
            exists = connection.execute(
                text(
                    "SELECT EXISTS (SELECT 1 FROM information_schema.schemata "
                    "WHERE schema_name = :schema_name)"
                ),
                {"schema_name": self.test_schema},
            ).scalar_one()
            if exists:
                raise RuntimeError("Generated isolated PostgreSQL schema already exists.")
            quoted_schema = connection.dialect.identifier_preparer.quote(
                self.test_schema
            )
            connection.exec_driver_sql(f"CREATE SCHEMA {quoted_schema}")

        isolated_query = dict(self.url.query)
        isolated_query["options"] = f"-csearch_path={self.test_schema}"
        self.engine = create_engine(
            self.url.set(query=isolated_query),
            pool_size=5,
            max_overflow=0,
        )

        def verify_checkout(dbapi_connection, _connection_record, _connection_proxy):
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute("SELECT current_database(), current_schema()")
                database, schema = cursor.fetchone()
            finally:
                cursor.close()
            if database != "receptiai_test" or schema != self.test_schema:
                raise RuntimeError(
                    "Widget ORM connection escaped its verified database/schema scope."
                )

        event.listen(self.engine, "checkout", verify_checkout)
        Base.metadata.create_all(
            self.engine,
            tables=[
                Business.__table__,
                Customer.__table__,
                ConversationSession.__table__,
                CustomerVerificationRateLimit.__table__,
                CustomerVerificationTransaction.__table__,
            ],
        )
        with self.engine.connect() as connection:
            self._verify_connection(connection, self.test_schema)
        self.now = datetime.now(timezone.utc)

    def tearDown(self):
        engine = getattr(self, "engine", None)
        if engine is not None:
            engine.dispose()

    def _create_business(self, db, suffix):
        namespace = uuid4().hex
        business = Business(
            slug=f"widget-pg-{namespace}-{suffix}",
            name=f"Widget PostgreSQL {namespace[:8]} {suffix}",
            industry="Testing",
            phone=f"9{namespace[:9]}",
            email=f"{namespace}-{suffix}@example.test",
        )
        db.add(business)
        db.flush()
        return business.id

    def _create_session(self, db, business_id, *, channel="web"):
        namespace = uuid4().hex
        session = ConversationSession(
            business_id=business_id,
            channel=channel,
            status="active",
            access_token_hash=hashlib.sha256(
                f"access:{namespace}".encode()
            ).hexdigest(),
            channel_identity_hash=hashlib.sha256(
                f"channel:{namespace}".encode()
            ).hexdigest(),
            active_identity_hash=hashlib.sha256(
                f"active:{namespace}".encode()
            ).hexdigest(),
            started_at=self.now,
            last_activity_at=self.now,
            expires_at=self.now + timedelta(hours=1),
        )
        db.add(session)
        db.flush()
        return session.id

    def _create_business_and_session(self, *, channel="web"):
        with Session(self.engine) as db:
            business_id = self._create_business(db, "primary")
            session_id = self._create_session(db, business_id, channel=channel)
            db.commit()
        return business_id, session_id

    def _start(self, business_id, session_id, *, phone=PHONE_A, now=None):
        with Session(self.engine) as db:
            return start_widget_verification(
                db,
                business_id=business_id,
                session_id=session_id,
                channel="web",
                phone=phone,
                secret=TEST_SECRET,
                client=object(),
                now=now or self.now,
            )

    def _complete(
        self, business_id, session_id, transaction_id, provider, *, channel="web"
    ):
        with Session(self.engine) as db:
            return complete_widget_verification(
                db,
                business_id=business_id,
                session_id=session_id,
                channel=channel,
                transaction_id=transaction_id,
                access_token="mock-widget-token",
                client=provider,
                secret=TEST_SECRET,
            )

    def test_same_transaction_is_consumed_once_under_parallel_completion(self):
        business_id, session_id = self._create_business_and_session()
        transaction_id, _expires_at = self._start(business_id, session_id)
        provider_entered = threading.Event()
        release_provider = threading.Event()
        provider_calls = []
        calls_lock = threading.Lock()

        class BlockingProvider:
            def verify_access_token(self, _access_token):
                with calls_lock:
                    provider_calls.append(True)
                provider_entered.set()
                if not release_provider.wait(timeout=15):
                    raise RuntimeError("Mock provider release timed out.")
                return PHONE_A

        provider = BlockingProvider()

        def complete():
            try:
                return self._complete(
                    business_id, session_id, transaction_id, provider
                )
            except HTTPException:
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(complete)
            self.assertTrue(provider_entered.wait(timeout=10))
            second = pool.submit(complete)
            self.assertFalse(second.result(timeout=10))
            release_provider.set()
            self.assertTrue(first.result(timeout=15))

        self.assertEqual(len(provider_calls), 1)
        transaction_hash = hashlib.sha256(transaction_id.encode("utf-8")).hexdigest()
        with Session(self.engine) as db:
            transaction = db.get(CustomerVerificationTransaction, transaction_hash)
            session = db.get(ConversationSession, session_id)
            self.assertEqual(transaction.status, "consumed")
            self.assertIsNotNone(session.customer_verified_at)

    def test_different_transactions_cannot_bind_different_phone_identities(self):
        business_id, session_id = self._create_business_and_session()
        transaction_a, _ = self._start(business_id, session_id, phone=PHONE_A)
        entered = [threading.Event(), threading.Event()]
        release = threading.Event()

        class BlockingProvider:
            def __init__(self, phone, index):
                self.phone = phone
                self.index = index

            def verify_access_token(self, _access_token):
                entered[self.index].set()
                if not release.wait(timeout=15):
                    raise RuntimeError("Mock provider release timed out.")
                return self.phone

        def complete(transaction_id, provider):
            try:
                return self._complete(
                    business_id, session_id, transaction_id, provider
                )
            except HTTPException:
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(
                complete, transaction_a, BlockingProvider(PHONE_A, 0)
            )
            self.assertTrue(entered[0].wait(timeout=10))
            transaction_b, _ = self._start(
                business_id,
                session_id,
                phone=PHONE_B,
                now=self.now + timedelta(seconds=1),
            )
            second = pool.submit(
                complete, transaction_b, BlockingProvider(PHONE_B, 1)
            )
            self.assertTrue(entered[1].wait(timeout=10))
            release.set()
            outcomes = [first.result(timeout=15), second.result(timeout=15)]

        self.assertEqual(sum(outcome is True for outcome in outcomes), 1)
        with Session(self.engine) as db:
            session = db.get(ConversationSession, session_id)
            self.assertIn(
                session.verified_phone_hash,
                {
                    verified_phone_digest(
                        business_id, "web", PHONE_A, secret=TEST_SECRET
                    ),
                    verified_phone_digest(
                        business_id, "web", PHONE_B, secret=TEST_SECRET
                    ),
                },
            )
            transactions = db.scalars(
                select(CustomerVerificationTransaction).where(
                    CustomerVerificationTransaction.session_id == session_id
                )
            ).all()
            self.assertEqual(
                sum(transaction.status == "consumed" for transaction in transactions),
                1,
            )

    def test_transaction_expiring_during_provider_call_cannot_bind_session(self):
        business_id, session_id = self._create_business_and_session()
        transaction_id, _expires_at = self._start(business_id, session_id)
        provider_entered = threading.Event()
        release_provider = threading.Event()

        class BlockingProvider:
            def verify_access_token(self, _access_token):
                provider_entered.set()
                if not release_provider.wait(timeout=15):
                    raise RuntimeError("Mock provider release timed out.")
                return PHONE_A

        def complete():
            try:
                return self._complete(
                    business_id, session_id, transaction_id, BlockingProvider()
                )
            except HTTPException:
                return False

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(complete)
            self.assertTrue(provider_entered.wait(timeout=10))
            transaction_hash = hashlib.sha256(
                transaction_id.encode("utf-8")
            ).hexdigest()
            with Session(self.engine) as db:
                transaction = db.get(
                    CustomerVerificationTransaction, transaction_hash
                )
                transaction.expires_at = datetime.now(timezone.utc) - timedelta(
                    seconds=1
                )
                db.commit()
            release_provider.set()
            self.assertFalse(future.result(timeout=15))

        with Session(self.engine) as db:
            transaction = db.get(
                CustomerVerificationTransaction, transaction_hash
            )
            session = db.get(ConversationSession, session_id)
            self.assertEqual(transaction.status, "expired")
            self.assertIsNone(session.customer_verified_at)

    def test_transaction_cannot_be_reused_across_business_session_or_channel(self):
        with Session(self.engine) as db:
            business_a = self._create_business(db, "a")
            session_a = self._create_session(db, business_a)
            session_a_other = self._create_session(db, business_a)
            session_a_whatsapp = self._create_session(
                db, business_a, channel="whatsapp"
            )
            business_b = self._create_business(db, "b")
            session_b = self._create_session(db, business_b)
            db.commit()
        transaction_id, _ = self._start(business_a, session_a)
        provider_calls = []

        class Provider:
            def verify_access_token(self, _access_token):
                provider_calls.append(True)
                return PHONE_A

        attempts = (
            (business_a, session_a_other, "web"),
            (business_b, session_b, "web"),
            (business_a, session_a_whatsapp, "whatsapp"),
        )
        for business_id, session_id, channel in attempts:
            with self.subTest(
                business_id=business_id, session_id=session_id, channel=channel
            ):
                with Session(self.engine) as db:
                    with self.assertRaises(HTTPException):
                        complete_widget_verification(
                            db,
                            business_id=business_id,
                            session_id=session_id,
                            channel=channel,
                            transaction_id=transaction_id,
                            access_token="mock-widget-token",
                            client=Provider(),
                            secret=TEST_SECRET,
                        )
        self.assertEqual(provider_calls, [])
        transaction_hash = hashlib.sha256(transaction_id.encode("utf-8")).hexdigest()
        with Session(self.engine) as db:
            self.assertEqual(
                db.get(CustomerVerificationTransaction, transaction_hash).status,
                "pending",
            )

    def test_concurrent_widget_starts_reserve_phone_quota_atomically(self):
        with Session(self.engine) as db:
            business_id = self._create_business(db, "rate-limit")
            session_ids = [
                self._create_session(db, business_id),
                self._create_session(db, business_id),
            ]
            db.commit()
        barrier = threading.Barrier(2)

        def start(session_id):
            barrier.wait(timeout=10)
            try:
                return self._start(business_id, session_id)[0]
            except HTTPException as error:
                if error.status_code == 429:
                    return None
                raise

        with patch.dict(os.environ, {"OTP_MAX_SENDS_PER_HOUR": "1"}):
            with ThreadPoolExecutor(max_workers=2) as pool:
                transaction_ids = list(pool.map(start, session_ids))

        self.assertEqual(
            sum(transaction_id is not None for transaction_id in transaction_ids), 1
        )
        with Session(self.engine) as db:
            limits = db.scalars(select(CustomerVerificationRateLimit)).all()
            transactions = db.scalars(
                select(CustomerVerificationTransaction)
            ).all()
            self.assertEqual(len(limits), 1)
            self.assertEqual(limits[0].send_count, 1)
            self.assertEqual(len(transactions), 1)


if __name__ == "__main__":
    unittest.main()
