"""Development-only WhatsApp simulator integration tests.

Drives ``POST /dev/whatsapp-sim/inbound`` through the real route, real
identity-based session resolution, real turn claiming, real
``orchestrate_conversation``, real ``reception_graph``/ToolNode/tool
wrapper, durable ledger and real completion — with only the external
LLM boundary faked. Uses an isolated SQLite file engine so ToolNode
executor threads and heartbeat sessions get real connections.
"""

import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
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
from app.api.routes.whatsapp_simulator import router as sim_router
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
from app.services.customer_verification_service import verified_phone_digest


NOW = datetime.now(timezone.utc)
PHONE_A = "+15550001111"
PHONE_B = "+15550002222"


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


class WhatsAppSimulatorTests(unittest.TestCase):
    def setUp(self):
        self.settings = patch.dict(
            os.environ,
            {
                "APP_ENV": "development",
                "WHATSAPP_SIMULATOR_ENABLED": "true",
                "CONVERSATION_SESSION_TTL_HOURS": "24",
                "CONVERSATION_TURN_LEASE_SECONDS": "90",
                "CONVERSATION_TURN_HEARTBEAT_SECONDS": "20",
                "CONVERSATION_TURN_MAX_RECOVERIES": "3",
                "OTP_HASH_SECRET": "w" * 48,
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
                        slug="biz-one",
                        public_slug="biz-one",
                        name="Biz One",
                        industry="Health",
                        phone="111",
                        email="one@example.test",
                    ),
                    Business(
                        id=2,
                        slug="biz-two",
                        public_slug="biz-two",
                        name="Biz Two",
                        industry="Health",
                        phone="222",
                        email="two@example.test",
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
        self.app.include_router(sim_router)

        def override_get_db():
            with Session(self.engine) as db:
                yield db

        self.app.dependency_overrides[get_db] = override_get_db
        self.client = TestClient(self.app)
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

    def _inbound(
        self,
        business_id=1,
        from_phone=PHONE_A,
        text="Hello",
        provider_message_id=None,
    ):
        payload = {
            "business_id": business_id,
            "from_phone": from_phone,
            "text": text,
        }
        if provider_message_id is not None:
            payload["provider_message_id"] = provider_message_id
        return self.client.post("/dev/whatsapp-sim/inbound", json=payload)

    def _sessions(self, business_id=None, channel="whatsapp"):
        with Session(self.engine) as db:
            query = select(ConversationSession).where(
                ConversationSession.channel == channel
            )
            if business_id is not None:
                query = query.where(
                    ConversationSession.business_id == business_id
                )
            return db.scalars(query.order_by(ConversationSession.id)).all()

    def _events(self, session_id):
        with Session(self.engine) as db:
            return db.scalars(
                select(ConversationMessage)
                .where(ConversationMessage.session_id == session_id)
                .order_by(ConversationMessage.sequence_no)
            ).all()

    def _turns(self, session_id=None):
        with Session(self.engine) as db:
            query = select(ConversationTurn)
            if session_id is not None:
                query = query.where(ConversationTurn.session_id == session_id)
            return db.scalars(query).all()

    # -------------------------------------------------------------
    # Gate
    # -------------------------------------------------------------

    def test_disabled_without_both_env_conditions(self):
        fake = self._use_llm([AIMessage(content="Hi")])

        # Missing WHATSAPP_SIMULATOR_ENABLED.
        with patch.dict(os.environ, {"WHATSAPP_SIMULATOR_ENABLED": ""}):
            response = self._inbound(text="Hello")
        self.assertEqual(response.status_code, 404)

        # Wrong APP_ENV.
        with patch.dict(
            os.environ, {"APP_ENV": "production"}
        ):
            response = self._inbound(text="Hello")
        self.assertEqual(response.status_code, 404)

        self.assertEqual(self._sessions(), [])
        self.assertEqual(self._turns(), [])
        self.assertEqual(fake.calls, 0)

    # -------------------------------------------------------------
    # Validation
    # -------------------------------------------------------------

    def test_malformed_phone_and_empty_text_are_rejected(self):
        self._use_llm([AIMessage(content="Hi")])

        bad_phone = self._inbound(from_phone="not-a-phone", text="Hello")
        self.assertEqual(bad_phone.status_code, 422)

        relative_phone = self._inbound(from_phone="5551234567", text="Hello")
        self.assertEqual(relative_phone.status_code, 422)

        empty_text = self._inbound(text="")
        self.assertEqual(empty_text.status_code, 422)

        missing_business = self._inbound(business_id=999, text="Hello")
        self.assertEqual(missing_business.status_code, 404)

        blank_provider_id = self._inbound(
            text="Hello", provider_message_id="   "
        )
        self.assertEqual(blank_provider_id.status_code, 422)

        self.assertEqual(self._sessions(), [])
        self.assertEqual(self._turns(), [])

    # -------------------------------------------------------------
    # Session lifecycle
    # -------------------------------------------------------------

    def test_first_inbound_creates_session_and_completes_turn(self):
        fake = self._use_llm(
            [
                _service_lookup_call("wa-call-1"),
                AIMessage(content="Consultation is a 30 minute service."),
            ]
        )

        response = self._inbound(
            text="What services do you offer?",
            provider_message_id="wamid.test.1",
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(),
            {"response": "Consultation is a 30 minute service.", "replayed": False},
        )

        sessions = self._sessions(business_id=1)
        self.assertEqual(len(sessions), 1)
        session = sessions[0]
        self.assertEqual(session.channel, "whatsapp")
        self.assertEqual(session.business_id, 1)
        # Phone identity never auto-attaches or verifies a customer.
        self.assertIsNone(session.customer_id)
        self.assertIsNone(session.customer_verified_at)
        self.assertIsNone(session.verified_phone_hash)

        turns = self._turns(session.id)
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0].status, "completed")

        events = self._events(session.id)
        self.assertEqual(
            [e.event_type for e in events],
            [
                "user_message",
                "tool_call",
                "tool_result",
                "assistant_message",
            ],
        )
        decoded = decode_history(events)
        self.assertEqual(len(decoded), 4)
        self.assertEqual(fake.calls, 2)

    def test_second_message_resumes_same_session(self):
        fake = self._use_llm(
            [
                _service_lookup_call("wa-call-1"),
                AIMessage(content="First answer."),
                AIMessage(content="Second answer."),
            ]
        )

        first = self._inbound(text="Hi", provider_message_id="wamid.a1")
        self.assertEqual(first.status_code, 200, first.text)
        session_id = self._sessions(business_id=1)[0].id

        second = self._inbound(text="More info", provider_message_id="wamid.a2")
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json()["response"], "Second answer.")

        self.assertEqual(len(self._sessions(business_id=1)), 1)
        turns = self._turns(session_id)
        self.assertEqual(len(turns), 2)
        self.assertTrue(all(t.status == "completed" for t in turns))

        # The second turn's only LLM call (plain reply, no tool cycle)
        # saw history reconstructed from persisted events.
        kinds = [
            type(m).__name__
            for m in fake.seen[2]
            if not isinstance(m, SystemMessage)
        ]
        self.assertEqual(
            kinds,
            ["HumanMessage", "AIMessage", "ToolMessage", "AIMessage", "HumanMessage"],
        )

    def test_different_phones_get_separate_sessions(self):
        self._use_llm([AIMessage(content="Hello")])

        self._inbound(from_phone=PHONE_A, text="A", provider_message_id="w1")
        self._inbound(from_phone=PHONE_B, text="B", provider_message_id="w2")

        sessions = self._sessions(business_id=1)
        self.assertEqual(len(sessions), 2)
        self.assertNotEqual(sessions[0].id, sessions[1].id)

    def test_different_businesses_cannot_share_sessions(self):
        self._use_llm([AIMessage(content="Hello")])

        self._inbound(business_id=1, from_phone=PHONE_A,
                      text="One", provider_message_id="w1")
        self._inbound(business_id=2, from_phone=PHONE_A,
                      text="Two", provider_message_id="w2")

        sessions_one = self._sessions(business_id=1)
        sessions_two = self._sessions(business_id=2)
        self.assertEqual(len(sessions_one), 1)
        self.assertEqual(len(sessions_two), 1)
        self.assertNotEqual(sessions_one[0].id, sessions_two[0].id)

    def test_matching_customer_phone_does_not_attach_or_verify(self):
        self._use_llm([AIMessage(content="Hello")])
        with Session(self.engine) as db:
            db.add(
                Customer(
                    business_id=1,
                    name="Existing Customer",
                    phone=PHONE_A,
                )
            )
            db.commit()

        response = self._inbound(text="Hi", provider_message_id="w-cust")
        self.assertEqual(response.status_code, 200, response.text)

        session = self._sessions(business_id=1)[0]
        self.assertIsNone(session.customer_id)
        self.assertIsNone(session.customer_verified_at)
        self.assertIsNone(session.verified_phone_hash)

    def test_expired_session_is_not_resumed(self):
        self._use_llm(
            [AIMessage(content="First."), AIMessage(content="Second.")]
        )
        self._inbound(text="Hi", provider_message_id="w-exp-1")
        old_session = self._sessions(business_id=1)[0]

        with Session(self.engine) as db:
            session = db.get(ConversationSession, old_session.id)
            session.expires_at = datetime.now(timezone.utc) - timedelta(
                seconds=1
            )
            db.commit()

        self._inbound(text="Again", provider_message_id="w-exp-2")

        sessions = self._sessions(business_id=1)
        self.assertEqual(len(sessions), 2)
        new_session = next(s for s in sessions if s.id != old_session.id)
        with Session(self.engine) as db:
            expired = db.get(ConversationSession, old_session.id)
        self.assertEqual(expired.status, "expired")
        self.assertNotEqual(new_session.id, old_session.id)

    # -------------------------------------------------------------
    # Idempotency
    # -------------------------------------------------------------

    def test_duplicate_provider_message_replays_without_reexecuting(self):
        fake = self._use_llm(
            [
                _service_lookup_call("wa-dup-1"),
                AIMessage(content="Booked lookup done."),
            ]
        )

        first = self._inbound(
            text="What services?", provider_message_id="wamid.dup"
        )
        self.assertEqual(first.status_code, 200, first.text)
        self.assertFalse(first.json()["replayed"])

        second = self._inbound(
            text="What services?", provider_message_id="wamid.dup"
        )
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json(), first.json() | {"replayed": True})

        # No second turn, no second operation, no extra LLM calls.
        self.assertEqual(len(self._turns()), 1)
        with Session(self.engine) as db:
            ops = db.scalars(select(ConversationToolOperation)).all()
        self.assertEqual(len(ops), 1)
        self.assertEqual(fake.calls, 2)

    def test_missing_provider_id_generates_unique_turns(self):
        fake = self._use_llm([AIMessage(content="Hello")])

        first = self._inbound(text="One")
        second = self._inbound(text="Two")

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        session = self._sessions(business_id=1)[0]
        self.assertEqual(len(self._turns(session.id)), 2)
        self.assertEqual(fake.calls, 2)

    def test_duplicate_delivery_after_verification_never_double_books(self):
        """A verified WhatsApp session booking survives redelivery."""
        from datetime import date, time

        with Session(self.engine) as db:
            customer = Customer(
                business_id=1, name="Verified", phone=PHONE_A
            )
            resource = Resource(
                business_id=1, name="Practitioner", resource_type="staff"
            )
            db.add_all([customer, resource])
            db.flush()
            db.add(ResourceService(resource_id=resource.id, service_id=41))
            booking_date = date(2026, 12, 20)
            db.add(
                ResourceAvailability(
                    resource_id=resource.id,
                    day_of_week=booking_date.weekday(),
                    start_time=time(9, 0),
                    end_time=time(17, 0),
                    slot_duration=30,
                )
            )
            db.commit()
            resource_id = resource.id
            customer_id = customer.id

        def _book_call(call_id):
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": call_id,
                        "name": "book_appointment",
                        "args": {
                            "resource_id": resource_id,
                            "service_id": 41,
                            "appointment_date": "2026-12-20",
                            "start_time": "10:00",
                        },
                        "type": "tool_call",
                    }
                ],
            )

        fake = self._use_llm(
            [
                AIMessage(content="Hi there."),
                _book_call("wa-book-1"),
                AIMessage(content="Booked."),
            ]
        )
        # Establish verification the way OTP completion would have.
        self._inbound(text="Hi", provider_message_id="wamid.verify")
        with Session(self.engine) as db:
            session = db.scalar(
                select(ConversationSession).where(
                    ConversationSession.channel == "whatsapp"
                )
            )
            session.customer_id = customer_id
            session.customer_verified_at = NOW
            session.verified_phone_hash = verified_phone_digest(
                1, "whatsapp", PHONE_A
            )
            db.commit()

        first = self._inbound(
            text="Book me a consultation",
            provider_message_id="wamid.book",
        )
        self.assertEqual(first.status_code, 200, first.text)

        def _appointment_count():
            with Session(self.engine) as db:
                return len(
                    db.scalars(
                        select(Appointment).where(
                            Appointment.business_id == 1
                        )
                    ).all()
                )

        self.assertEqual(_appointment_count(), 1)

        second = self._inbound(
            text="Book me a consultation",
            provider_message_id="wamid.book",
        )
        self.assertEqual(second.status_code, 200, second.text)
        self.assertTrue(second.json()["replayed"])
        self.assertEqual(_appointment_count(), 1)
        self.assertEqual(len(self._turns()), 2)

    # -------------------------------------------------------------
    # Concurrency
    # -------------------------------------------------------------

    def test_concurrent_inbound_creates_one_session_and_one_turn(self):
        import threading

        release = threading.Event()

        class BlockingLLM(RecordingFakeLLM):
            entered = False

            def invoke(self, messages):
                if not self.entered:
                    self.entered = True
                    release.wait(timeout=15)
                return super().invoke(messages)

        fake = BlockingLLM([AIMessage(content="Concurrent answer.")])
        self._llm_patcher = patch.object(
            graph_module, "_get_llm_with_tools", return_value=fake
        )
        self._llm_patcher.start()

        results = {}

        def send(tag, provider_id):
            results[tag] = self._inbound(
                text="Hello", provider_message_id=provider_id
            )

        first = threading.Thread(
            target=send, args=("a", "wamid.conc.a"), daemon=True
        )
        first.start()
        # Wait until the first request is inside the blocked LLM call,
        # guaranteeing its turn is claimed and running.
        deadline = datetime.now() + timedelta(seconds=15)
        while not fake.entered and datetime.now() < deadline:
            threading.Event().wait(0.01)
        self.assertTrue(fake.entered)

        second = threading.Thread(
            target=send, args=("b", "wamid.conc.b"), daemon=True
        )
        second.start()
        second.join(timeout=30)
        release.set()
        first.join(timeout=30)

        self.assertEqual(len(self._sessions(business_id=1)), 1)
        codes = {tag: r.status_code for tag, r in results.items()}
        # The blocked first request completes; the concurrent second
        # request is rejected by the active-turn guard — never a
        # duplicate session or duplicate business operation.
        self.assertEqual(codes["a"], 200)
        self.assertEqual(codes["b"], 409)
        turns = self._turns()
        completed = [t for t in turns if t.status == "completed"]
        self.assertEqual(len(completed), 1)


if __name__ == "__main__":
    unittest.main()
