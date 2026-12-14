from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from langchain_core.messages import AIMessage
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.ai.context_manager import get_context
from app.database.base import Base
from app.models.appointment import Appointment
from app.models.appointment_service import AppointmentService
from app.models.appointment_status_history import AppointmentStatusHistory
from app.models.business import Business
from app.models.conversation_message import ConversationMessage
from app.models.conversation_session import ConversationSession
from app.models.conversation_tool_operation import ConversationToolOperation
from app.models.conversation_turn import ConversationTurn
from app.models.customer import Customer
from app.models.customer_memory import CustomerMemory
from app.models.resource import Resource
from app.models.resource_service import ResourceService
from app.models.service import Service
from app.services.conversation_orchestrator import orchestrate_conversation
from app.services.conversation_turn_service import claim_conversation_turn
from app.services.customer_memory_service import upsert_customer_memory


NOW = datetime.now(timezone.utc)


class CapturingGraph:
    def __init__(self, *, callback=None):
        self.state = None
        self.context = None
        self.callback = callback

    def invoke(self, state, config=None):
        self.state = state
        self.context = get_context()
        if self.callback is not None:
            self.callback(self.context)
        return {
            "messages": [
                *state["messages"],
                AIMessage(content="A verified response."),
            ]
        }


class ConversationOrchestratorTests(unittest.TestCase):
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
                CustomerMemory.__table__,
                Resource.__table__,
                Service.__table__,
                ResourceService.__table__,
                Appointment.__table__,
                AppointmentService.__table__,
                AppointmentStatusHistory.__table__,
            ],
        )
        with Session(self.engine) as db:
            db.add_all(
                [
                    Business(
                        id=1,
                        slug="orchestrator-one",
                        name="Orchestrator One",
                        industry="Testing",
                        phone="111",
                        email="one@example.test",
                    ),
                    Business(
                        id=2,
                        slug="orchestrator-two",
                        name="Orchestrator Two",
                        industry="Testing",
                        phone="222",
                        email="two@example.test",
                    ),
                    Customer(id=11, business_id=1, name="Customer One", phone="100"),
                    Customer(id=22, business_id=2, name="Customer Two", phone="200"),
                    Resource(
                        id=31,
                        business_id=1,
                        name="Practitioner",
                        resource_type="staff",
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
            db.flush()
            db.add(ResourceService(resource_id=31, service_id=41))
            db.commit()

    def tearDown(self):
        self.engine.dispose()

    def _session(
        self,
        db,
        *,
        business_id=1,
        channel="website",
        customer_id=None,
        verified=False,
        status="active",
        expires_at=None,
    ):
        session = ConversationSession(
            business_id=business_id,
            customer_id=customer_id,
            channel=channel,
            status=status,
            started_at=NOW,
            last_activity_at=NOW,
            expires_at=expires_at or NOW + timedelta(hours=1),
            customer_verified_at=NOW if verified else None,
            verified_phone_hash="verified-hash" if verified else None,
        )
        db.add(session)
        db.commit()
        db.refresh(session)
        return session.id

    def _run(self, session_id, graph, *, business_id=1, channel="website"):
        with Session(self.engine) as db:
            session = db.get(ConversationSession, session_id)
            with patch("app.ai.agent.reception_graph", graph):
                return orchestrate_conversation(
                    db,
                    business_id=business_id,
                    channel=channel,
                    session=session,
                    message="Hello",
                )

    def test_verified_customer_memory_is_loaded_into_agent_context(self):
        with Session(self.engine) as db:
            session_id = self._session(
                db,
                customer_id=11,
                verified=True,
            )
            upsert_customer_memory(
                db,
                business_id=1,
                customer_id=11,
                summary="Prefers weekday mornings.",
                preferences={"appointment_time": "weekday morning"},
                through_sequence_no=3,
            )

        graph = CapturingGraph()
        result = self._run(session_id, graph)

        self.assertEqual(result.response, "A verified response.")
        self.assertEqual(graph.context.customer_id, 11)
        self.assertTrue(graph.context.customer_verified)
        self.assertEqual(
            graph.context.customer_memory_summary,
            "Prefers weekday mornings.",
        )
        self.assertEqual(
            graph.context.customer_memory_preferences,
            {"appointment_time": "weekday morning"},
        )
        self.assertEqual(graph.context.business_id, 1)
        self.assertEqual(graph.context.channel, "website")

    def test_anonymous_session_does_not_load_verified_customer_memory(self):
        with Session(self.engine) as db:
            session_id = self._session(db, customer_id=11, verified=False)
            upsert_customer_memory(
                db,
                business_id=1,
                customer_id=11,
                summary="Private customer preference.",
                preferences={},
                through_sequence_no=1,
            )

        graph = CapturingGraph()
        self._run(session_id, graph)

        self.assertIsNone(graph.context.customer_id)
        self.assertFalse(graph.context.customer_verified)
        self.assertIsNone(graph.context.customer_memory_summary)
        self.assertIsNone(graph.context.customer_memory_preferences)

    def test_invalid_business_channel_closed_or_expired_session_is_rejected(self):
        invalid_cases = [
            {"business_id": 2, "channel": "website", "status": "active"},
            {"business_id": 1, "channel": "web", "status": "active"},
            {"business_id": 1, "channel": "website", "status": "closed"},
            {
                "business_id": 1,
                "channel": "website",
                "status": "active",
                "expires_at": NOW - timedelta(seconds=1),
            },
        ]
        for case in invalid_cases:
            with self.subTest(case=case):
                with Session(self.engine) as db:
                    session_id = self._session(db, **case)
                graph = CapturingGraph()
                with self.assertRaises(HTTPException):
                    self._run(
                        session_id,
                        graph,
                        business_id=1,
                        channel="website",
                    )
                self.assertIsNone(graph.state)

    def test_empty_memory_and_trivial_chat_do_not_create_memory(self):
        with Session(self.engine) as db:
            session_id = self._session(db)
            result = upsert_customer_memory(
                db,
                business_id=1,
                customer_id=11,
                summary=" ",
                preferences={},
                through_sequence_no=0,
            )
            self.assertIsNone(result)

        graph = CapturingGraph()
        with patch("app.ai.agent.reception_graph", graph):
            with Session(self.engine) as db:
                session = db.get(ConversationSession, session_id)
                result = orchestrate_conversation(
                    db,
                    business_id=1,
                    channel="website",
                    session=session,
                    message="Hi",
                )
                memory_count = len(
                    db.scalars(select(CustomerMemory)).all()
                )
        self.assertEqual(result.response, "A verified response.")
        self.assertEqual(memory_count, 0)

    def test_memory_read_failure_does_not_prevent_committed_booking(self):
        with Session(self.engine) as db:
            session_id = self._session(db, customer_id=11, verified=True)

        def create_booking(context):
            from app.services.booking_service import create_booking as booking_service

            booking_service(
                db=context.db,
                business_id=1,
                customer_id=11,
                resource_id=31,
                service_id=41,
                appointment_date=NOW.date() + timedelta(days=1),
                start_time=datetime.strptime("10:00", "%H:%M").time(),
            )

        graph = CapturingGraph(callback=create_booking)
        with patch(
            "app.services.conversation_orchestrator.get_customer_memory",
            side_effect=SQLAlchemyError("memory store unavailable"),
        ), patch(
            "app.services.booking_service.get_available_slots",
            return_value=[datetime.strptime("10:00", "%H:%M").time()],
        ), patch("app.ai.agent.reception_graph", graph):
            with Session(self.engine) as db:
                session = db.get(ConversationSession, session_id)
                result = orchestrate_conversation(
                    db,
                    business_id=1,
                    channel="website",
                    session=session,
                    message="Please book an appointment.",
                )
                booking_count = db.scalar(
                    select(func.count()).select_from(Appointment)
                )

        self.assertEqual(result.response, "A verified response.")
        self.assertEqual(booking_count, 1)
        self.assertIsNone(graph.context.customer_memory_summary)

    def test_durable_turn_persists_ordered_user_and_assistant_events(self):
        with Session(self.engine) as db:
            session_id = self._session(db)
            session = db.get(ConversationSession, session_id)
            claim = claim_conversation_turn(
                db,
                business_id=1,
                session_id=session_id,
                channel="website",
                message="Hello",
                idempotency_key="orchestrator-key",
                now=NOW,
            )
            graph = CapturingGraph(
                callback=lambda context: self.assertFalse(
                    context.db.in_transaction()
                )
            )
            with patch("app.ai.agent.reception_graph", graph):
                result = orchestrate_conversation(
                    db,
                    business_id=1,
                    channel="website",
                    session=session,
                    message="Hello",
                    turn_claim=claim,
                )
            turn = db.get(ConversationTurn, claim.turn_id)
            events = db.scalars(
                select(ConversationMessage)
                .where(ConversationMessage.turn_id == claim.turn_id)
                .order_by(ConversationMessage.sequence_no)
            ).all()

        self.assertEqual(result.response, "A verified response.")
        self.assertEqual(turn.status, "completed")
        self.assertEqual(
            [(event.event_type, event.sender, event.message) for event in events],
            [
                ("user_message", "user", "Hello"),
                ("assistant_message", "assistant", "A verified response."),
            ],
        )
        self.assertEqual(len(graph.state["messages"]), 1)

    def test_agent_failure_after_execution_starts_is_terminal_and_safe(self):
        with Session(self.engine) as db:
            session_id = self._session(db)
            session = db.get(ConversationSession, session_id)
            claim = claim_conversation_turn(
                db,
                business_id=1,
                session_id=session_id,
                channel="website",
                message="Book an appointment",
                idempotency_key="failing-agent-key",
                now=NOW,
            )

            class FailedGraph:
                def invoke(self, _state, config=None):
                    raise RuntimeError("sensitive provider exception")

            with patch("app.ai.agent.reception_graph", FailedGraph()):
                with self.assertRaisesRegex(RuntimeError, "sensitive provider exception"):
                    orchestrate_conversation(
                        db,
                        business_id=1,
                        channel="website",
                        session=session,
                        message="Book an appointment",
                        turn_claim=claim,
                    )
            turn = db.get(ConversationTurn, claim.turn_id)

        self.assertEqual(turn.status, "failed")
        self.assertEqual(turn.failure_code, "execution_outcome_unknown")
        self.assertNotIn("sensitive", turn.failure_code)

    def test_pre_execution_failure_is_recoverable(self):
        with Session(self.engine) as db:
            session_id = self._session(db)
            session = db.get(ConversationSession, session_id)
            claim = claim_conversation_turn(
                db,
                business_id=1,
                session_id=session_id,
                channel="website",
                message="Hello",
                idempotency_key="pre-execution-key",
                now=NOW,
            )
            with patch(
                "app.services.conversation_orchestrator.decode_history",
                side_effect=RuntimeError("history read failed"),
            ):
                with self.assertRaisesRegex(RuntimeError, "history read failed"):
                    orchestrate_conversation(
                        db,
                        business_id=1,
                        channel="website",
                        session=session,
                        message="Hello",
                        turn_claim=claim,
                    )
            turn = db.get(ConversationTurn, claim.turn_id)

        self.assertEqual(turn.status, "recoverable")
        self.assertEqual(turn.failure_code, "safe_to_retry")


if __name__ == "__main__":
    unittest.main()
