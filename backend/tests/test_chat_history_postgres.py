"""Opt-in PostgreSQL integration tests for GET /chat/history.

Set RECEPTIAI_POSTGRES_TEST_URL to a PostgreSQL URL whose database is exactly
``receptiai_test``. The tests append uniquely named fixtures inside a fresh,
uniquely named schema and never truncate or delete existing test data.
"""

import os
import unittest
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.api.routes.chat import router as chat_router
from app.api.conversation_cookies import (
    browser_identity_cookie_name,
    session_credential_cookie_name,
)
from app.database.base import Base
from app.database.database import get_db
from app.models.business import Business
from app.models.conversation_message import ConversationMessage
from app.models.conversation_session import ConversationSession
from app.models.conversation_tool_operation import ConversationToolOperation
from app.models.conversation_turn import ConversationTurn
from app.models.customer import Customer
from app.services.conversation_service import (
    WEBSITE_CHANNEL,
    create_conversation_session,
)


ORIGIN = "https://widget.example.test"


class ChatHistoryPostgreSQLTests(unittest.TestCase):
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
            raise RuntimeError("PostgreSQL integration tests require a PostgreSQL URL.")
        if url.database != "receptiai_test":
            raise RuntimeError(
                "PostgreSQL integration tests may connect only to receptiai_test."
            )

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
                cls.test_schema = f"receptiai_it_{uuid4().hex}"
                exists = connection.execute(
                    text(
                        "SELECT EXISTS (SELECT 1 FROM information_schema.schemata "
                        "WHERE schema_name = :schema_name)"
                    ),
                    {"schema_name": cls.test_schema},
                ).scalar_one()
                if exists:
                    raise RuntimeError(
                        "Generated PostgreSQL test schema already exists."
                    )
                connection.exec_driver_sql(f'CREATE SCHEMA "{cls.test_schema}"')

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
                if (
                    database_name != "receptiai_test"
                    or current_schema != cls.test_schema
                ):
                    raise RuntimeError(
                        "PostgreSQL integration connection did not resolve to its "
                        "isolated test schema."
                    )
            Base.metadata.create_all(
                cls.engine,
                tables=[
                    Business.__table__,
                    Customer.__table__,
                    ConversationSession.__table__,
                    ConversationTurn.__table__,
                    ConversationToolOperation.__table__,
                    ConversationMessage.__table__,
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
                    "conversation_turns",
                    "conversation_tool_operations",
                    "conversation_messages",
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
        self.namespace = uuid4().hex
        self.settings_patch = patch.dict(
            os.environ,
            {
                "CONVERSATION_SESSION_TTL_HOURS": "24",
                "CONVERSATION_COOKIE_PREFIX": "receptiai_pg_it",
                "CONVERSATION_COOKIE_SECURE": "false",
                "CONVERSATION_COOKIE_SAMESITE": "lax",
                "CONVERSATION_COOKIE_PATH": "/",
                "FRONTEND_ALLOWED_ORIGINS": ORIGIN,
            },
        )
        self.settings_patch.start()
        self.addCleanup(self.settings_patch.stop)

        self.app = FastAPI()
        self.app.include_router(chat_router)

        def override_get_db():
            with Session(self.engine) as db:
                yield db

        self.app.dependency_overrides[get_db] = override_get_db
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)

        with Session(self.engine) as db:
            self.business_id = self._new_business(db, "primary")
            self.other_business_id = self._new_business(db, "other")
            db.commit()
        self.business_slug = f"pg-hist-{self.namespace}-primary"
        self.other_business_slug = f"pg-hist-{self.namespace}-other"

    def _new_business(self, db, suffix):
        slug = f"pg-hist-{self.namespace}-{suffix}"
        business = Business(
            slug=slug,
            public_slug=slug,
            name=f"PostgreSQL history {self.namespace[:8]} {suffix}",
            industry="Testing",
            phone=f"9{self.namespace[:9]}",
            email=f"{self.namespace}-{suffix}@example.test",
            verification_status="VERIFIED",
        )
        db.add(business)
        db.flush()
        return business.id

    def _create_session(self, business_id=None):
        identity = f"{self.namespace}-visitor-{uuid4().hex[:8]}"
        with Session(self.engine) as db:
            session, credential = create_conversation_session(
                db,
                business_id or self.business_id,
                expires_in=timedelta(hours=12),
                channel=WEBSITE_CHANNEL,
                channel_identity=identity,
            )
            return session.id, credential

    def _set_credential_cookie(self, business_id, credential):
        self.client.cookies.set(
            session_credential_cookie_name(business_id),
            credential,
            domain="testserver.local",
            path="/",
        )
        self.client.cookies.set(
            browser_identity_cookie_name(),
            f"{self.namespace}-identity",
            domain="testserver.local",
            path="/",
        )

    def _get_history(self, slug=None, *, origin=ORIGIN):
        return self.client.get(
            "/chat/history",
            params={"business_slug": slug or self.business_slug},
            headers={"Origin": origin},
        )

    def _append(self, session_id, sender, message, event_type, sequence_no):
        with Session(self.engine) as db:
            db.add(
                ConversationMessage(
                    session_id=session_id,
                    sender=sender,
                    message=message,
                    sequence_no=sequence_no,
                    event_type=event_type,
                )
            )
            db.commit()

    def test_valid_session_returns_ordered_customer_visible_history(self):
        session_id, credential = self._create_session()
        self._set_credential_cookie(self.business_id, credential)
        for sequence_no, sender, message, event_type in (
            (1, "user", "Hello", "user_message"),
            (2, "assistant", "Hi there", "assistant_message"),
            (3, "user", "Book a visit", "user_message"),
            (4, "assistant", "Sure", "assistant_message"),
        ):
            self._append(session_id, sender, message, event_type, sequence_no)

        response = self._get_history()

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers.get("cache-control"), "private, no-store")
        self.assertEqual(
            response.json(),
            {
                "messages": [
                    {"sender": "user", "message": "Hello", "sequence_no": 1},
                    {"sender": "assistant", "message": "Hi there", "sequence_no": 2},
                    {
                        "sender": "user",
                        "message": "Book a visit",
                        "sequence_no": 3,
                    },
                    {"sender": "assistant", "message": "Sure", "sequence_no": 4},
                ]
            },
        )

    def test_empty_session_returns_empty_list(self):
        _session_id, credential = self._create_session()
        self._set_credential_cookie(self.business_id, credential)

        response = self._get_history()

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"messages": []})

    def test_invalid_credential_is_rejected(self):
        self._set_credential_cookie(self.business_id, "forged-pg-credential")

        response = self._get_history()

        self.assertEqual(response.status_code, 404)

    def test_missing_credential_is_rejected(self):
        response = self._get_history()

        self.assertEqual(response.status_code, 401)

    def test_cross_business_credential_is_rejected(self):
        _other_session_id, other_credential = self._create_session(
            self.other_business_id
        )
        self._set_credential_cookie(self.business_id, other_credential)

        response = self._get_history(self.business_slug)

        self.assertEqual(response.status_code, 404)

        self.client.cookies.clear()
        self._set_credential_cookie(self.other_business_id, other_credential)
        own = self._get_history(self.other_business_slug)
        self.assertEqual(own.status_code, 200, own.text)
        self.assertEqual(own.json(), {"messages": []})

    def test_internal_tool_events_are_excluded(self):
        session_id, credential = self._create_session()
        self._set_credential_cookie(self.business_id, credential)
        self._append(session_id, "user", "Book", "user_message", 1)
        self._append(
            session_id,
            "assistant",
            "internal tool call payload",
            "tool_call",
            2,
        )
        self._append(
            session_id,
            "tool",
            "raw tool output",
            "tool_result",
            3,
        )
        self._append(
            session_id,
            "tool",
            "tool failure detail",
            "tool_error",
            4,
        )
        self._append(
            session_id,
            "system",
            "legacy internal note",
            "legacy_message",
            5,
        )
        self._append(
            session_id, "assistant", "Done", "assistant_message", 6
        )

        response = self._get_history()

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(),
            {
                "messages": [
                    {"sender": "user", "message": "Book", "sequence_no": 1},
                    {"sender": "assistant", "message": "Done", "sequence_no": 6},
                ]
            },
        )

    def test_get_preserves_session_state_and_sets_no_cookies(self):
        session_id, credential = self._create_session()
        self._set_credential_cookie(self.business_id, credential)
        self._append(session_id, "user", "Hi", "user_message", 1)
        with Session(self.engine) as db:
            before = db.get(ConversationSession, session_id)
            expiry_before = before.expires_at
            activity_before = before.last_activity_at

        response = self._get_history()

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("set-cookie", response.headers)
        with Session(self.engine) as db:
            after = db.get(ConversationSession, session_id)
            self.assertEqual(after.expires_at, expiry_before)
            self.assertEqual(after.last_activity_at, activity_before)
            self.assertEqual(after.status, "active")
            count = db.scalar(
                select(func.count())
                .select_from(ConversationSession)
                .where(ConversationSession.business_id == self.business_id)
            )
        self.assertEqual(count, 1)

    def test_untrusted_origin_is_rejected(self):
        _session_id, credential = self._create_session()
        self._set_credential_cookie(self.business_id, credential)

        response = self._get_history(origin="https://attacker.example")

        self.assertEqual(response.status_code, 403)
