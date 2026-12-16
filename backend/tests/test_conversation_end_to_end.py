"""End-to-end integration tests: real orchestrator + real LangGraph.

These tests drive the full durable conversation path — session, real
turn claim, real ``orchestrate_conversation``, real ``reception_graph``,
real ``ToolNode``/tool wrapper, durable tool-operation ledger, and real
turn completion — with only the external LLM boundary faked.
"""

import os
import tempfile
import unittest
from datetime import date, datetime, time, timedelta, timezone
from unittest.mock import patch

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
from app.database.base import Base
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
from app.services.conversation_orchestrator import orchestrate_conversation
from app.services.conversation_turn_service import claim_conversation_turn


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


def _service_lookup_call(call_id, service_name="Consultation"):
    return AIMessage(
        content="",
        tool_calls=[
            {
                "id": call_id,
                "name": "find_service_by_name",
                "args": {"service_name": service_name},
                "type": "tool_call",
            }
        ],
    )


class ConversationEndToEndTests(unittest.TestCase):
    def setUp(self):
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
        self.session_factory = sessionmaker(
            bind=self.engine, expire_on_commit=False
        )
        with self.session_factory() as db:
            db.add(
                Business(
                    id=1,
                    slug="e2e-conversation",
                    name="E2E Conversation",
                    industry="Testing",
                    phone="111",
                    email="e2e@example.test",
                )
            )
            db.add(
                Service(
                    id=41,
                    business_id=1,
                    name="Consultation",
                    duration_minutes=30,
                    price=100,
                )
            )
            db.commit()
        self._llm_patcher = None

    def tearDown(self):
        if self._llm_patcher is not None:
            self._llm_patcher.stop()
        graph_module._llm_with_tools = None
        self.engine.dispose()
        os.remove(self.db_path)

    def _use_llm(self, responses):
        fake = RecordingFakeLLM(responses)
        self._llm_patcher = patch.object(
            graph_module,
            "_get_llm_with_tools",
            return_value=fake,
        )
        self._llm_patcher.start()
        return fake

    def _new_session(self, db):
        session = ConversationSession(
            business_id=1,
            channel="website",
            status="active",
            started_at=NOW,
            last_activity_at=NOW,
            expires_at=NOW + timedelta(hours=1),
        )
        db.add(session)
        db.commit()
        return session

    def _run_turn(self, db, session, message, idempotency_key):
        # SQLite returns naive datetimes; expiring keeps the bulk-update
        # evaluator from comparing a stale naive expires_at against the
        # aware claim clock (PostgreSQL returns tz-aware values).
        db.expire(session)
        claim = claim_conversation_turn(
            db,
            business_id=1,
            session_id=session.id,
            channel="website",
            message=message,
            idempotency_key=idempotency_key,
            now=NOW,
        )
        result = orchestrate_conversation(
            db,
            business_id=1,
            channel="website",
            session=session,
            message=message,
            turn_claim=claim,
        )
        return claim, result

    def _session_events(self, db, session_id):
        return db.scalars(
            select(ConversationMessage)
            .where(ConversationMessage.session_id == session_id)
            .order_by(ConversationMessage.sequence_no)
        ).all()

    # -------------------------------------------------------------
    # Scenario 1: complete durable turn through the real pipeline
    # -------------------------------------------------------------

    def test_complete_durable_turn_with_real_tool_execution(self):
        fake = self._use_llm(
            [
                _service_lookup_call("e2e-call-1"),
                AIMessage(content="Consultation is a 30 minute service."),
            ]
        )
        with self.session_factory() as db:
            session = self._new_session(db)
            session_id = session.id
            claim, result = self._run_turn(
                db, session, "What services do you offer?", "e2e-turn-1"
            )

            turn = db.get(ConversationTurn, claim.turn_id)
            operations = db.scalars(
                select(ConversationToolOperation).where(
                    ConversationToolOperation.turn_id == claim.turn_id
                )
            ).all()
            events = self._session_events(db, session_id)

        # Turn lifecycle completed through the real completion service.
        self.assertEqual(turn.status, "completed")
        self.assertIsNotNone(turn.completed_at)
        self.assertEqual(result.response, "Consultation is a 30 minute service.")

        # Exactly one durable operation, executed successfully.
        self.assertEqual(len(operations), 1)
        operation = operations[0]
        self.assertEqual(operation.status, "succeeded")
        self.assertEqual(operation.tool_name, "find_service_by_name")
        self.assertEqual(operation.turn_id, claim.turn_id)
        self.assertEqual(operation.session_id, session_id)
        self.assertIsNotNone(operation.completed_at)

        # Persisted event sequence: user, tool_call, tool_result,
        # assistant — strictly ordered per session.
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
        self.assertEqual(
            len({event.sequence_no for event in events}), len(events)
        )

        # Tool-call/result pairing is intact.
        call_event = events[1]
        result_event = events[2]
        stored_call = call_event.tool_calls[0]
        self.assertEqual(stored_call["id"], "e2e-call-1")
        self.assertEqual(stored_call["name"], "find_service_by_name")
        self.assertEqual(result_event.tool_call_id, "e2e-call-1")
        self.assertEqual(result_event.tool_name, "find_service_by_name")
        self.assertEqual(result_event.tool_operation_id, operation.id)

        # Redaction: find_service_by_name has no safe argument fields,
        # so persisted call args must be empty.
        self.assertEqual(stored_call["args"], {})

        # decode_history reconstructs the full exchange without error.
        decoded = decode_history(events)
        self.assertEqual(len(decoded), 4)
        self.assertIsInstance(decoded[0], HumanMessage)
        self.assertEqual(decoded[0].content, "What services do you offer?")
        self.assertIsInstance(decoded[1], AIMessage)
        self.assertTrue(decoded[1].tool_calls)
        self.assertEqual(decoded[1].tool_calls[0]["id"], "e2e-call-1")
        self.assertIsInstance(decoded[2], ToolMessage)
        self.assertEqual(decoded[2].tool_call_id, "e2e-call-1")
        self.assertIsInstance(decoded[3], AIMessage)
        self.assertEqual(
            decoded[3].content, "Consultation is a 30 minute service."
        )

        # The real LLM was invoked twice: tool-call cycle + final answer.
        self.assertEqual(fake.calls, 2)

    # -------------------------------------------------------------
    # Scenario 2: multi-turn history reconstruction
    # -------------------------------------------------------------

    def test_second_turn_receives_reconstructed_tool_history(self):
        fake = self._use_llm(
            [
                _service_lookup_call("e2e-call-1"),
                AIMessage(content="Consultation takes thirty minutes."),
                AIMessage(content="Anything else I can help with?"),
            ]
        )
        with self.session_factory() as db:
            session = self._new_session(db)
            session_id = session.id

            claim_one, result_one = self._run_turn(
                db, session, "Do you have a consultation service?", "e2e-mt-1"
            )
            claim_two, result_two = self._run_turn(
                db, session, "How long does it take?", "e2e-mt-2"
            )

            turn_one = db.get(ConversationTurn, claim_one.turn_id)
            turn_two = db.get(ConversationTurn, claim_two.turn_id)
            events = self._session_events(db, session_id)

        self.assertEqual(turn_one.status, "completed")
        self.assertEqual(turn_two.status, "completed")
        self.assertEqual(
            result_two.response, "Anything else I can help with?"
        )

        # Second LLM invocation must see history rebuilt from persisted
        # events — not injected state.
        self.assertEqual(fake.calls, 3)
        second_call_messages = [
            m for m in fake.seen[2] if not isinstance(m, SystemMessage)
        ]
        kinds = [type(m).__name__ for m in second_call_messages]
        self.assertEqual(
            kinds,
            [
                "HumanMessage",
                "AIMessage",
                "ToolMessage",
                "AIMessage",
                "HumanMessage",
            ],
        )
        self.assertEqual(
            second_call_messages[0].content,
            "Do you have a consultation service?",
        )
        self.assertTrue(second_call_messages[1].tool_calls)
        self.assertEqual(
            second_call_messages[1].tool_calls[0]["id"], "e2e-call-1"
        )
        self.assertEqual(second_call_messages[1].tool_calls[0]["name"], "find_service_by_name")
        self.assertEqual(second_call_messages[2].tool_call_id, "e2e-call-1")
        self.assertIn("Consultation", second_call_messages[2].content)
        self.assertEqual(
            second_call_messages[3].content,
            "Consultation takes thirty minutes.",
        )
        self.assertEqual(
            second_call_messages[4].content, "How long does it take?"
        )

        # Persisted history remains decodable and correctly paired.
        decoded = decode_history(events)
        self.assertEqual(len(decoded), 6)
        self.assertEqual(
            [type(m).__name__ for m in decoded],
            [
                "HumanMessage",
                "AIMessage",
                "ToolMessage",
                "AIMessage",
                "HumanMessage",
                "AIMessage",
            ],
        )
        tool_messages = [
            m for m in decoded if isinstance(m, ToolMessage)
        ]
        self.assertEqual(len(tool_messages), 1)
        self.assertEqual(tool_messages[0].tool_call_id, "e2e-call-1")


    # -------------------------------------------------------------
    # Scenario: non-durable path (turn_claim=None)
    # -------------------------------------------------------------

    def test_non_durable_turn_persists_events_without_turn_row(self):
        fake = self._use_llm([AIMessage(content="Hello from the assistant.")])
        with self.session_factory() as db:
            session = self._new_session(db)
            session_id = session.id

            result = orchestrate_conversation(
                db,
                business_id=1,
                channel="website",
                session=session,
                message="Hi there",
            )

            turns = db.scalars(
                select(ConversationTurn).where(
                    ConversationTurn.session_id == session_id
                )
            ).all()
            operations = db.scalars(select(ConversationToolOperation)).all()
            events = self._session_events(db, session_id)

        self.assertEqual(result.response, "Hello from the assistant.")
        self.assertEqual(result.session_id, session_id)

        # No durable turn or tool-operation rows on the non-durable path.
        self.assertEqual(turns, [])
        self.assertEqual(operations, [])

        # User + assistant events persisted after the response, in order.
        self.assertEqual(
            [event.event_type for event in events],
            ["user_message", "assistant_message"],
        )
        self.assertEqual(
            [event.sequence_no for event in events], [1, 2]
        )
        self.assertEqual(events[0].message, "Hi there")
        self.assertEqual(events[0].sender, "user")
        self.assertEqual(events[1].message, "Hello from the assistant.")
        self.assertEqual(events[1].sender, "assistant")

        decoded = decode_history(events)
        self.assertEqual(len(decoded), 2)
        self.assertIsInstance(decoded[0], HumanMessage)
        self.assertIsInstance(decoded[1], AIMessage)
        self.assertEqual(fake.calls, 1)

    # -------------------------------------------------------------
    # Scenario: crash after committed business operation
    # -------------------------------------------------------------

    _BOOKING_DATE = date(2026, 12, 20)  # Sunday -> weekday() == 6

    def _book_appointment_call(self, call_id):
        return AIMessage(
            content="",
            tool_calls=[
                {
                    "id": call_id,
                    "name": "book_appointment",
                    "args": {
                        "resource_id": 31,
                        "service_id": 41,
                        "appointment_date": "2026-12-20",
                        "start_time": "10:00",
                    },
                    "type": "tool_call",
                }
            ],
        )

    def _verified_session(self, db):
        db.add(
            Customer(
                id=11,
                business_id=1,
                name="Verified Customer",
                phone="+15550000000",
            )
        )
        db.add(
            Resource(
                id=31,
                business_id=1,
                name="Practitioner",
                resource_type="staff",
            )
        )
        db.flush()
        db.add(ResourceService(resource_id=31, service_id=41))
        db.add(
            ResourceAvailability(
                resource_id=31,
                day_of_week=self._BOOKING_DATE.weekday(),
                start_time=time(9, 0),
                end_time=time(17, 0),
                slot_duration=30,
            )
        )
        session = ConversationSession(
            business_id=1,
            channel="website",
            status="active",
            started_at=NOW,
            last_activity_at=NOW,
            expires_at=NOW + timedelta(hours=1),
            customer_id=11,
            customer_verified_at=NOW,
            verified_phone_hash="f" * 64,
        )
        db.add(session)
        db.commit()
        return session

    def _appointment_count(self, db):
        return len(
            db.scalars(
                select(Appointment).where(Appointment.business_id == 1)
            ).all()
        )

    def test_crash_after_committed_booking_recovers_without_duplicate(self):
        # Turn 1: tool executes and commits, then the provider crashes
        # before the assistant response is produced.
        fake = self._use_llm(
            [
                self._book_appointment_call("crash-call-1"),
                Exception("provider crash after tool commit"),
            ]
        )
        with self.session_factory() as db:
            session = self._verified_session(db)
            session_id = session.id
            db.expire(session)
            claim_one = claim_conversation_turn(
                db,
                business_id=1,
                session_id=session_id,
                channel="website",
                message="Book me a consultation",
                idempotency_key="crash-turn",
                now=NOW,
            )
            with self.assertRaises(Exception):
                orchestrate_conversation(
                    db,
                    business_id=1,
                    channel="website",
                    session=session,
                    message="Book me a consultation",
                    turn_claim=claim_one,
                )

            turn = db.get(ConversationTurn, claim_one.turn_id)
            operations = db.scalars(
                select(ConversationToolOperation).where(
                    ConversationToolOperation.turn_id == claim_one.turn_id
                )
            ).all()
            events = [
                e
                for e in self._session_events(db, session_id)
                if e.turn_id == claim_one.turn_id
            ]
            appointment_count_after_crash = self._appointment_count(db)

        # The business effect and ledger entry survived the crash.
        self.assertEqual(appointment_count_after_crash, 1)
        self.assertEqual(turn.status, "failed")
        self.assertEqual(turn.failure_code, "execution_outcome_unknown")
        self.assertEqual(len(operations), 1)
        self.assertEqual(operations[0].status, "succeeded")
        self.assertEqual(operations[0].tool_name, "book_appointment")
        self.assertEqual(
            [event.event_type for event in events],
            ["user_message", "tool_call", "tool_result"],
        )

        # Retry through the real claim path with the same idempotency
        # key: the failed turn is reclaimed with a new fence.
        self._llm_patcher.stop()
        fake_retry = self._use_llm(
            [
                self._book_appointment_call("crash-call-2"),
                AIMessage(content="Your appointment is booked."),
            ]
        )
        with self.session_factory() as db:
            session = db.get(ConversationSession, session_id)
            db.expire(session)
            claim_two, result = self._run_turn(
                db,
                session,
                "Book me a consultation",
                "crash-turn",
            )

            turn = db.get(ConversationTurn, claim_two.turn_id)
            operations = db.scalars(
                select(ConversationToolOperation).where(
                    ConversationToolOperation.turn_id == claim_two.turn_id
                )
            ).all()
            events = self._session_events(db, session_id)
            appointment_count_after_retry = self._appointment_count(db)

        # Same turn reclaimed: attempt incremented, new fence, completed.
        self.assertEqual(claim_two.turn_id, claim_one.turn_id)
        self.assertEqual(claim_two.attempt_count, 2)
        self.assertEqual(turn.status, "completed")
        self.assertEqual(result.response, "Your appointment is booked.")

        # The succeeded operation was reused via its canonical
        # business-operation fingerprint — the tool never re-executed,
        # so exactly one appointment exists.
        self.assertEqual(appointment_count_after_retry, 1)
        self.assertEqual(len(operations), 1)
        operation = operations[0]
        self.assertEqual(operation.status, "succeeded")
        self.assertEqual(
            {ref["tool_call_id"] for ref in operation.tool_call_refs},
            {"crash-call-1", "crash-call-2"},
        )

        # History is consistent and decodable across both attempts.
        decoded = decode_history(events)
        self.assertTrue(decoded)
        assistant_events = [
            e for e in events if e.event_type == "assistant_message"
        ]
        self.assertEqual(len(assistant_events), 1)
        self.assertEqual(
            assistant_events[0].message, "Your appointment is booked."
        )
        self.assertEqual(fake_retry.calls, 2)


if __name__ == "__main__":
    unittest.main()
