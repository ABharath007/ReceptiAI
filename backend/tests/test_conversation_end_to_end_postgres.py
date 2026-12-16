"""Opt-in PostgreSQL end-to-end conversation pipeline tests.

Mirrors the SQLite scenarios in ``test_conversation_end_to_end.py``
against the dedicated ``receptiai_test`` database: real turn claiming,
real ``orchestrate_conversation``, real ``reception_graph``, real
``ToolNode``/tool wrapper, durable tool-operation ledger, real turn
completion, and crash-after-commit recovery — with only the external
LLM boundary faked.
"""

from datetime import date, datetime, time, timedelta, timezone
import os
from pathlib import Path
import unittest
from uuid import uuid4

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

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
from unittest.mock import patch


_BOOKING_DATE = date(2026, 12, 20)  # Sunday -> weekday() == 6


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


class ConversationEndToEndPostgreSQLTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raw_url = os.getenv("RECEPTIAI_POSTGRES_TEST_URL")
        if not raw_url:
            raise unittest.SkipTest(
                "Set RECEPTIAI_POSTGRES_TEST_URL to run PostgreSQL "
                "end-to-end conversation tests."
            )
        try:
            url = make_url(raw_url)
        except Exception:
            raise RuntimeError(
                "RECEPTIAI_POSTGRES_TEST_URL is not a valid SQLAlchemy URL."
            ) from None
        if url.get_backend_name() != "postgresql" or url.database != "receptiai_test":
            raise RuntimeError(
                "PostgreSQL end-to-end tests may connect only to "
                "receptiai_test."
            )

        cls.base_engine = create_engine(url, pool_size=5, max_overflow=10)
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
                connection.exec_driver_sql(f'CREATE SCHEMA "{cls.test_schema}"')

            cls.engine = create_engine(
                url,
                connect_args={"options": f"-c search_path={cls.test_schema}"},
                pool_size=5,
                max_overflow=10,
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
            with cls.engine.connect() as connection:
                database_name, current_schema = connection.execute(
                    text("SELECT current_database(), current_schema()")
                ).one()
                if (
                    database_name != "receptiai_test"
                    or current_schema != cls.test_schema
                ):
                    raise RuntimeError(
                        "PostgreSQL test connection is outside its isolated schema."
                    )
        except Exception:
            cls.base_engine.dispose()
            engine = getattr(cls, "engine", None)
            if engine is not None:
                engine.dispose()
            raise

        cls.session_factory = sessionmaker(
            bind=cls.engine, expire_on_commit=False
        )

    @classmethod
    def tearDownClass(cls):
        engine = getattr(cls, "engine", None)
        if engine is not None:
            with cls.base_engine.begin() as connection:
                connection.exec_driver_sql(
                    f'DROP SCHEMA IF EXISTS "{cls.test_schema}" CASCADE'
                )
            engine.dispose()
        base_engine = getattr(cls, "base_engine", None)
        if base_engine is not None:
            base_engine.dispose()

    def setUp(self):
        self.namespace = uuid4().hex
        self.now = datetime.now(timezone.utc)
        self._llm_patcher = None
        with self.session_factory() as db:
            business = Business(
                slug=f"e2e-pg-{self.namespace}",
                name=f"E2E PG {self.namespace[:8]}",
                industry="Testing",
                phone=f"9{self.namespace[:9]}",
                email=f"{self.namespace}@example.test",
            )
            db.add(business)
            db.flush()
            self.business_id = business.id
            service = Service(
                business_id=self.business_id,
                name="Consultation",
                duration_minutes=30,
                price=100,
            )
            db.add(service)
            db.flush()
            self.service_id = service.id
            db.commit()

    def tearDown(self):
        if self._llm_patcher is not None:
            self._llm_patcher.stop()
        graph_module._llm_with_tools = None

    def _use_llm(self, responses):
        fake = RecordingFakeLLM(responses)
        self._llm_patcher = patch.object(
            graph_module,
            "_get_llm_with_tools",
            return_value=fake,
        )
        self._llm_patcher.start()
        return fake

    def _new_session(self, db, **overrides):
        fields = {
            "business_id": self.business_id,
            "channel": "website",
            "status": "active",
            "started_at": self.now,
            "last_activity_at": self.now,
            "expires_at": self.now + timedelta(hours=1),
        }
        fields.update(overrides)
        session = ConversationSession(**fields)
        db.add(session)
        db.commit()
        return session

    def _run_turn(self, db, session, message, idempotency_key):
        db.expire(session)
        claim = claim_conversation_turn(
            db,
            business_id=self.business_id,
            session_id=session.id,
            channel="website",
            message=message,
            idempotency_key=idempotency_key,
            now=self.now,
        )
        result = orchestrate_conversation(
            db,
            business_id=self.business_id,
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

    def _service_lookup_call(self, call_id):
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

    # -------------------------------------------------------------
    # Scenario 1: durable turn through the real pipeline on PG
    # -------------------------------------------------------------

    def test_durable_turn_with_real_tool_execution_postgres(self):
        fake = self._use_llm(
            [
                self._service_lookup_call(f"pg-e2e-{self.namespace}"),
                AIMessage(content="Consultation is a 30 minute service."),
            ]
        )
        with self.session_factory() as db:
            session = self._new_session(db)
            session_id = session.id
            claim, result = self._run_turn(
                db,
                session,
                "What services do you offer?",
                f"pg-turn-{self.namespace}",
            )

            turn = db.get(ConversationTurn, claim.turn_id)
            operations = db.scalars(
                select(ConversationToolOperation).where(
                    ConversationToolOperation.turn_id == claim.turn_id
                )
            ).all()
            events = self._session_events(db, session_id)

        self.assertEqual(turn.status, "completed")
        self.assertIsNotNone(turn.completed_at)
        self.assertEqual(
            result.response, "Consultation is a 30 minute service."
        )

        self.assertEqual(len(operations), 1)
        operation = operations[0]
        self.assertEqual(operation.status, "succeeded")
        self.assertEqual(operation.tool_name, "find_service_by_name")
        self.assertEqual(operation.turn_id, claim.turn_id)
        self.assertEqual(operation.session_id, session_id)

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

        call_event = events[1]
        result_event = events[2]
        stored_call = call_event.tool_calls[0]
        self.assertEqual(stored_call["args"], {})
        self.assertEqual(result_event.tool_call_id, stored_call["id"])
        self.assertEqual(result_event.tool_operation_id, operation.id)

        decoded = decode_history(events)
        self.assertEqual(len(decoded), 4)
        self.assertIsInstance(decoded[0], HumanMessage)
        self.assertIsInstance(decoded[1], AIMessage)
        self.assertTrue(decoded[1].tool_calls)
        self.assertIsInstance(decoded[2], ToolMessage)
        self.assertIsInstance(decoded[3], AIMessage)
        self.assertEqual(fake.calls, 2)

    # -------------------------------------------------------------
    # Scenario 2: crash after committed business operation on PG
    # -------------------------------------------------------------

    def _book_appointment_call(self, call_id):
        return AIMessage(
            content="",
            tool_calls=[
                {
                    "id": call_id,
                    "name": "book_appointment",
                    "args": {
                        "resource_id": self.resource_id,
                        "service_id": self.service_id,
                        "appointment_date": "2026-12-20",
                        "start_time": "10:00",
                    },
                    "type": "tool_call",
                }
            ],
        )

    def _seed_booking_fixtures(self, db):
        customer = Customer(
            business_id=self.business_id,
            name="Verified Customer",
            phone="+15550000000",
        )
        resource = Resource(
            business_id=self.business_id,
            name="Practitioner",
            resource_type="staff",
        )
        db.add_all([customer, resource])
        db.flush()
        db.add(ResourceService(
            resource_id=resource.id, service_id=self.service_id
        ))
        db.add(ResourceAvailability(
            resource_id=resource.id,
            day_of_week=_BOOKING_DATE.weekday(),
            start_time=time(9, 0),
            end_time=time(17, 0),
            slot_duration=30,
        ))
        self.customer_id = customer.id
        self.resource_id = resource.id
        db.commit()

    def _verified_session(self, db):
        self._seed_booking_fixtures(db)
        session = self._new_session(
            db,
            customer_id=self.customer_id,
            customer_verified_at=self.now,
            verified_phone_hash="f" * 64,
        )
        return session

    def _appointment_count(self, db):
        return len(
            db.scalars(
                select(Appointment).where(
                    Appointment.business_id == self.business_id
                )
            ).all()
        )

    def test_crash_after_committed_booking_recovers_postgres(self):
        with self.session_factory() as db:
            session = self._verified_session(db)
            session_id = session.id
            # Fixture IDs are generated by PostgreSQL sequences, so the
            # scripted tool calls can only be built after seeding.
            fake = self._use_llm(
                [
                    self._book_appointment_call(
                        f"pg-crash-{self.namespace}-1"
                    ),
                    Exception("provider crash after tool commit"),
                ]
            )
            db.expire(session)
            claim_one = claim_conversation_turn(
                db,
                business_id=self.business_id,
                session_id=session_id,
                channel="website",
                message="Book me a consultation",
                idempotency_key=f"pg-crash-{self.namespace}",
                now=self.now,
            )
            with self.assertRaises(Exception):
                orchestrate_conversation(
                    db,
                    business_id=self.business_id,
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
            appointments_after_crash = self._appointment_count(db)

        # The committed business effect and ledger entry survived.
        self.assertEqual(appointments_after_crash, 1)
        self.assertEqual(turn.status, "failed")
        self.assertEqual(turn.failure_code, "execution_outcome_unknown")
        self.assertEqual(len(operations), 1)
        self.assertEqual(operations[0].status, "succeeded")
        self.assertEqual(operations[0].tool_name, "book_appointment")
        self.assertEqual(
            [event.event_type for event in events],
            ["user_message", "tool_call", "tool_result"],
        )

        # Retry through the real claim path on a fresh session: the
        # failed turn is reclaimed under real PostgreSQL row locking.
        self._llm_patcher.stop()
        fake_retry = self._use_llm(
            [
                self._book_appointment_call(f"pg-crash-{self.namespace}-2"),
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
                f"pg-crash-{self.namespace}",
            )

            turn = db.get(ConversationTurn, claim_two.turn_id)
            operations = db.scalars(
                select(ConversationToolOperation).where(
                    ConversationToolOperation.turn_id == claim_two.turn_id
                )
            ).all()
            events = self._session_events(db, session_id)
            appointments_after_retry = self._appointment_count(db)

        self.assertEqual(claim_two.turn_id, claim_one.turn_id)
        self.assertEqual(claim_two.attempt_count, 2)
        self.assertGreater(claim_two.fencing_token, claim_one.fencing_token)
        self.assertEqual(turn.status, "completed")
        self.assertEqual(result.response, "Your appointment is booked.")

        # Canonical business-operation dedup replayed the committed
        # result — the booking never re-executed on PostgreSQL.
        self.assertEqual(appointments_after_retry, 1)
        self.assertEqual(len(operations), 1)
        operation = operations[0]
        self.assertEqual(operation.status, "succeeded")
        self.assertEqual(
            {ref["tool_call_id"] for ref in operation.tool_call_refs},
            {f"pg-crash-{self.namespace}-1", f"pg-crash-{self.namespace}-2"},
        )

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
