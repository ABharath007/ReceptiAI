"""Route-to-pipeline integration tests for the public chat endpoint.

Drives ``POST /chat/`` through the real route, real session
creation/resumption, real turn claiming, real ``orchestrate_conversation``,
real ``reception_graph``, real ``ToolNode``/tool wrapper, durable
tool-operation ledger and real turn completion — with only the external
LLM boundary faked. Uses an isolated SQLite file engine so ToolNode
executor threads and heartbeat sessions get real connections.
"""

import hashlib
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker

import app.ai.graph as graph_module
from app.ai.history_codec import decode_history
from app.api.conversation_cookies import (
    browser_identity_cookie_name,
    csrf_cookie_name,
    csrf_token_for_credential,
    session_credential_cookie_name,
)
from app.api.routes.chat import router as chat_router
from app.database.base import Base
from app.database.database import get_db
from app.models.appointment import Appointment
from app.models.appointment_service import AppointmentService
from app.models.appointment_status_history import AppointmentStatusHistory
from app.models.business import Business
from app.models.business_settings import BusinessSettings
from app.models.conversation_message import ConversationMessage
from app.models.conversation_session import ConversationSession
from app.models.conversation_tool_operation import ConversationToolOperation
from app.models.conversation_turn import ConversationTurn
from app.models.customer import Customer
from app.models.customer_memory import CustomerMemory
from app.models.resource import Resource
from app.models.resource_availability import ResourceAvailability
from app.models.resource_leave import ResourceLeave
from app.models.resource_service import ResourceService
from app.models.service import Service
from app.models.ticket import Ticket


ORIGIN = "https://widget.example.test"
NOW = datetime.now(timezone.utc)


class RecordingFakeLLM:
    """Scripted LLM that records every message list it receives."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0
        self.seen = []

    def invoke(self, messages):
        self.seen.append(list(messages))
        index = min(self.calls, len(self.responses) - 1)
        self.calls += 1
        response = self.responses[index]
        if callable(response):
            response = response()
        if isinstance(response, Exception):
            raise response
        return response


def _service_lookup_call(call_id):
    return AIMessage(
        content="",
        tool_calls=[
            {
                "id": call_id,
                "name": "find_service_by_name",
                "args": {"service_name": "Consultation"},
                "type": "tool_call",
            }
        ],
    )


class PublicConversationPipelineTests(unittest.TestCase):
    def setUp(self):
        self.settings = patch.dict(
            os.environ,
            {
                "CONVERSATION_SESSION_TTL_HOURS": "24",
                "CONVERSATION_TURN_LEASE_SECONDS": "90",
                "CONVERSATION_TURN_HEARTBEAT_SECONDS": "20",
                "CONVERSATION_TURN_MAX_RECOVERIES": "3",
                "CONVERSATION_COOKIE_PREFIX": "receptiai_test",
                "CONVERSATION_COOKIE_SECURE": "false",
                "CONVERSATION_COOKIE_SAMESITE": "lax",
                "CONVERSATION_COOKIE_PATH": "/",
                "FRONTEND_ALLOWED_ORIGINS": ORIGIN,
            },
        )
        self.settings.start()

        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.engine = create_engine(
            f"sqlite+pysqlite:///{self.db_path}",
            connect_args={"check_same_thread": False, "timeout": 30},
        )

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
                CustomerMemory.__table__,
                Resource.__table__,
                Service.__table__,
                ResourceService.__table__,
                Appointment.__table__,
                AppointmentService.__table__,
                AppointmentStatusHistory.__table__,
                Ticket.__table__,
                BusinessSettings.__table__,
                ResourceAvailability.__table__,
                ResourceLeave.__table__,
            ],
        )
        with Session(self.engine) as db:
            db.add_all(
                [
                    Business(
                        id=1,
                        slug="clinic-one",
                        public_slug="clinic-one",
                        name="Clinic One",
                        industry="Health",
                        phone="111",
                        email="one@example.test",
                        verification_status="VERIFIED",
                    ),
                    Business(
                        id=2,
                        slug="clinic-two",
                        public_slug="clinic-two",
                        name="Clinic Two",
                        industry="Health",
                        phone="222",
                        email="two@example.test",
                        verification_status="VERIFIED",
                    ),
                    Service(
                        id=41,
                        business_id=1,
                        name="Consultation",
                        duration_minutes=30,
                        price=100,
                    ),
                ]
            )
            db.commit()

        self.app = FastAPI()
        self.app.include_router(chat_router)

        def override_get_db():
            with Session(self.engine) as db:
                yield db

        self.app.dependency_overrides[get_db] = override_get_db
        self.client = TestClient(self.app)
        self.csrf_tokens = {}
        self._llm_patcher = None

    def tearDown(self):
        if self._llm_patcher is not None:
            self._llm_patcher.stop()
        graph_module._llm_with_tools = None
        self.client.close()
        self.engine.dispose()
        os.remove(self.db_path)
        self.settings.stop()

    # -------------------------------------------------------------
    # Helpers
    # -------------------------------------------------------------

    def _use_llm(self, responses):
        fake = RecordingFakeLLM(responses)
        self._llm_patcher = patch.object(
            graph_module,
            "_get_llm_with_tools",
            return_value=fake,
        )
        self._llm_patcher.start()
        return fake

    def _headers(self, business_slug="clinic-one", *, csrf=True):
        business_id = {"clinic-one": 1, "clinic-two": 2}[business_slug]
        headers = {"Origin": ORIGIN}
        csrf_value = self.csrf_tokens.get(business_id)
        if csrf and csrf_value:
            headers["X-CSRF-Token"] = csrf_value
        return headers

    def _chat(self, message, business_slug="clinic-one", idempotency_key=None):
        headers = self._headers(business_slug)
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        return self.client.post(
            "/chat/",
            json={"business_slug": business_slug, "message": message},
            headers=headers,
        )

    def _remember_csrf(self, response, business_slug="clinic-one"):
        token = response.headers.get("x-csrf-token")
        if token:
            business_id = {"clinic-one": 1, "clinic-two": 2}[business_slug]
            self.csrf_tokens[business_id] = token

    def _sessions(self, business_id=None):
        with Session(self.engine) as db:
            query = select(ConversationSession).order_by(
                ConversationSession.id
            )
            if business_id is not None:
                query = query.where(
                    ConversationSession.business_id == business_id
                )
            return db.scalars(query).all()

    def _events(self, session_id):
        with Session(self.engine) as db:
            return db.scalars(
                select(ConversationMessage)
                .where(ConversationMessage.session_id == session_id)
                .order_by(ConversationMessage.sequence_no)
            ).all()

    # -------------------------------------------------------------
    # Scenario A: new public session + first real durable turn
    # -------------------------------------------------------------

    def test_new_session_first_turn_runs_real_pipeline(self):
        fake = self._use_llm(
            [
                _service_lookup_call("route-call-1"),
                AIMessage(content="Consultation is a 30 minute service."),
            ]
        )

        response = self._chat(
            "What services do you offer?", idempotency_key="route-turn-1"
        )
        self._remember_csrf(response)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(), {"response": "Consultation is a 30 minute service."}
        )

        # Cookie security: credential is HttpOnly cookie-only, never JSON.
        credential_name = session_credential_cookie_name(1)
        credential = self.client.cookies.get(credential_name)
        self.assertTrue(credential)
        self.assertNotIn(credential, response.text)
        self.assertNotIn("session_id", response.json())
        self.assertTrue(self.client.cookies.get(browser_identity_cookie_name()))
        self.assertTrue(self.client.cookies.get(csrf_cookie_name(1)))
        session_cookie = next(
            value
            for value in response.headers.get_list("set-cookie")
            if value.startswith(f"{credential_name}=")
        )
        self.assertIn("HttpOnly", session_cookie)
        self.assertIn("SameSite=lax", session_cookie)
        self.assertIn("Path=/", session_cookie)

        sessions = self._sessions(business_id=1)
        self.assertEqual(len(sessions), 1)
        session = sessions[0]
        self.assertEqual(session.channel, "website")
        self.assertEqual(
            session.access_token_hash,
            hashlib.sha256(credential.encode("ascii")).hexdigest(),
        )

        with Session(self.engine) as db:
            turn = db.scalar(select(ConversationTurn))
            operations = db.scalars(
                select(ConversationToolOperation).where(
                    ConversationToolOperation.turn_id == turn.id
                )
            ).all()
        self.assertEqual(turn.status, "completed")
        self.assertEqual(turn.session_id, session.id)
        self.assertEqual(len(operations), 1)
        self.assertEqual(operations[0].status, "succeeded")
        self.assertEqual(operations[0].tool_name, "find_service_by_name")

        events = self._events(session.id)
        self.assertEqual(
            [event.event_type for event in events],
            [
                "user_message",
                "tool_call",
                "tool_result",
                "assistant_message",
            ],
        )
        self.assertEqual(
            [event.sequence_no for event in events],
            sorted(event.sequence_no for event in events),
        )
        self.assertEqual(events[1].tool_calls[0]["args"], {})
        self.assertEqual(events[2].tool_call_id, "route-call-1")
        decoded = decode_history(events)
        self.assertEqual(len(decoded), 4)
        self.assertEqual(fake.calls, 2)

    # -------------------------------------------------------------
    # Scenario B: resume via cookie and continue the conversation
    # -------------------------------------------------------------

    def test_second_request_resumes_session_and_receives_history(self):
        fake = self._use_llm(
            [
                _service_lookup_call("route-call-1"),
                AIMessage(content="First answer."),
                _service_lookup_call("route-call-2"),
                AIMessage(content="Second answer."),
            ]
        )

        first = self._chat(
            "What services do you offer?", idempotency_key="route-turn-a"
        )
        self._remember_csrf(first)
        self.assertEqual(first.status_code, 200, first.text)
        first_session_id = self._sessions(business_id=1)[0].id

        second = self._chat(
            "And again?", idempotency_key="route-turn-b"
        )
        self._remember_csrf(second)

        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json(), {"response": "Second answer."})

        # Same session resumed — no second session row was created.
        sessions = self._sessions(business_id=1)
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0].id, first_session_id)

        with Session(self.engine) as db:
            turns = db.scalars(
                select(ConversationTurn)
                .where(ConversationTurn.session_id == first_session_id)
                .order_by(ConversationTurn.created_at)
            ).all()
        self.assertEqual(len(turns), 2)
        self.assertTrue(all(turn.status == "completed" for turn in turns))

        events = self._events(first_session_id)
        self.assertEqual(
            [event.event_type for event in events],
            [
                "user_message",
                "tool_call",
                "tool_result",
                "assistant_message",
                "user_message",
                "tool_call",
                "tool_result",
                "assistant_message",
            ],
        )

        # The second turn's first LLM invocation received history
        # reconstructed from persisted events, ending with the new
        # user message.
        second_turn_messages = fake.seen[2]
        kinds = [type(message) for message in second_turn_messages]
        self.assertEqual(
            kinds,
            [
                SystemMessage,
                HumanMessage,
                AIMessage,
                ToolMessage,
                AIMessage,
                HumanMessage,
            ],
        )
        self.assertEqual(
            second_turn_messages[1].content, "What services do you offer?"
        )
        self.assertTrue(second_turn_messages[2].tool_calls)
        self.assertEqual(
            second_turn_messages[2].tool_calls[0]["id"], "route-call-1"
        )
        self.assertEqual(second_turn_messages[4].content, "First answer.")
        self.assertEqual(second_turn_messages[5].content, "And again?")

    # -------------------------------------------------------------
    # Security and isolation
    # -------------------------------------------------------------

    def test_invalid_credential_starts_new_session_without_resuming(self):
        self._use_llm(
            [
                _service_lookup_call("sec-call-1"),
                AIMessage(content="First."),
                AIMessage(content="Second."),
            ]
        )
        first = self._chat("Hello", idempotency_key="sec-turn-1")
        self._remember_csrf(first)
        self.assertEqual(first.status_code, 200, first.text)
        original_session_id = self._sessions(business_id=1)[0].id

        # Present a well-formed but unknown credential with its matching
        # CSRF token: CSRF validation passes, session lookup misses, and
        # the route must fall through to a fresh session — never resume.
        forged = "forged-credential-value"
        forged_csrf = csrf_token_for_credential(1, forged)
        self.client.cookies.set(
            session_credential_cookie_name(1),
            forged,
            domain="testserver.local",
            path="/",
        )
        self.client.cookies.set(
            csrf_cookie_name(1),
            forged_csrf,
            domain="testserver.local",
            path="/",
        )
        self.csrf_tokens[1] = forged_csrf
        # A new browser identity is required too: one active session per
        # channel identity, so the old identity would 409 instead.
        self.client.cookies.delete(
            browser_identity_cookie_name(),
            domain="testserver.local",
            path="/",
        )
        second = self._chat("Hello again", idempotency_key="sec-turn-2")

        self.assertEqual(second.status_code, 200, second.text)
        sessions = self._sessions(business_id=1)
        self.assertEqual(len(sessions), 2)
        new_session = next(s for s in sessions if s.id != original_session_id)
        self.assertEqual(new_session.business_id, 1)
        # Original session history untouched.
        self.assertEqual(
            [e.event_type for e in self._events(original_session_id)],
            ["user_message", "tool_call", "tool_result", "assistant_message"],
        )

    def test_credential_cannot_resume_another_businesss_session(self):
        self._use_llm(
            [
                _service_lookup_call("iso-call-1"),
                AIMessage(content="Clinic one answer."),
                AIMessage(content="Clinic two answer."),
            ]
        )
        first = self._chat("Hello one", idempotency_key="iso-turn-1")
        self._remember_csrf(first)
        self.assertEqual(first.status_code, 200, first.text)
        session_one = self._sessions(business_id=1)[0]
        credential_one = self.client.cookies.get(
            session_credential_cookie_name(1)
        )

        # Present business-1's credential under business-2's cookie name
        # with a correctly computed CSRF token for that pairing.
        self.client.cookies.set(
            session_credential_cookie_name(2),
            credential_one,
            domain="testserver.local",
            path="/",
        )
        self.client.cookies.set(
            csrf_cookie_name(2),
            csrf_token_for_credential(2, credential_one),
            domain="testserver.local",
            path="/",
        )
        self.csrf_tokens[2] = csrf_token_for_credential(2, credential_one)

        second = self._chat("Hello two", business_slug="clinic-two",
                            idempotency_key="iso-turn-2")
        self._remember_csrf(second, "clinic-two")

        self.assertEqual(second.status_code, 200, second.text)
        sessions_two = self._sessions(business_id=2)
        self.assertEqual(len(sessions_two), 1)
        self.assertNotEqual(sessions_two[0].id, session_one.id)
        self.assertEqual(sessions_two[0].business_id, 2)
        # Business-1 session gained no events from the cross attempt.
        self.assertEqual(
            [e.event_type for e in self._events(session_one.id)],
            ["user_message", "tool_call", "tool_result", "assistant_message"],
        )

    def test_expired_session_is_not_resumed(self):
        self._use_llm(
            [
                _service_lookup_call("exp-call-1"),
                AIMessage(content="First."),
                AIMessage(content="Second."),
            ]
        )
        first = self._chat("Hello", idempotency_key="exp-turn-1")
        self._remember_csrf(first)
        self.assertEqual(first.status_code, 200, first.text)
        session_one = self._sessions(business_id=1)[0]

        with Session(self.engine) as db:
            session = db.get(ConversationSession, session_one.id)
            session.expires_at = datetime.now(timezone.utc) - timedelta(
                seconds=1
            )
            db.commit()

        second = self._chat("Hello again", idempotency_key="exp-turn-2")
        self._remember_csrf(second)

        self.assertEqual(second.status_code, 200, second.text)
        sessions = self._sessions(business_id=1)
        self.assertEqual(len(sessions), 2)
        self.assertNotEqual(sessions[1].id, session_one.id)
        with Session(self.engine) as db:
            expired = db.get(ConversationSession, session_one.id)
        self.assertEqual(expired.status, "expired")


if __name__ == "__main__":
    unittest.main()
