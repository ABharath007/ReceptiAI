import json
import unittest
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

from fastapi import HTTPException
from langchain_core.messages import AIMessage, ToolMessage
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker

from app.ai.context import AgentContext
from app.ai.context_manager import get_context, reset_context, set_context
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
from app.models.resource import Resource
from app.models.resource_availability import ResourceAvailability
from app.models.resource_leave import ResourceLeave
from app.models.resource_service import ResourceService
from app.models.service import Service
from app.models.ticket import Ticket
from app.services.appointment_service import (
    cancel_customer_appointment,
    reschedule_customer_appointment,
)
from app.services.conversation_tool_operation_service import (
    persist_tool_call_batch,
    recover_pending_tool_operations,
    wrap_tool_call,
)
from app.services.conversation_turn_service import ConversationTurnClaim
from app.services.customer_service import create_or_attach_verified_customer
from app.services.ticket_service import close_ticket


class BusinessOperationIdempotencyTests(unittest.TestCase):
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
                BusinessSettings.__table__,
                Customer.__table__,
                ConversationSession.__table__,
                ConversationTurn.__table__,
                ConversationToolOperation.__table__,
                ConversationMessage.__table__,
                Resource.__table__,
                Service.__table__,
                ResourceService.__table__,
                ResourceAvailability.__table__,
                ResourceLeave.__table__,
                Appointment.__table__,
                AppointmentService.__table__,
                AppointmentStatusHistory.__table__,
                Ticket.__table__,
            ],
        )
        self.session_factory = sessionmaker(
            bind=self.engine,
            expire_on_commit=False,
        )
        with self.session_factory() as db:
            db.add_all(
                [
                    Business(
                        id=1,
                        slug="business-op-test",
                        name="Business Op Test",
                        industry="Testing",
                        phone="111",
                        email="ops@example.test",
                    ),
                    Customer(
                        id=10,
                        business_id=1,
                        name="Verified Customer",
                        phone="+15550000000",
                    ),
                    Resource(
                        id=20,
                        business_id=1,
                        name="Practitioner",
                        resource_type="staff",
                        is_active=True,
                    ),
                    Service(
                        id=30,
                        business_id=1,
                        name="Consultation",
                        duration_minutes=30,
                        price=100,
                        is_active=True,
                    ),
                ]
            )
            db.flush()
            db.add(BusinessSettings(business_id=1, timezone="UTC"))
            db.add(ResourceService(resource_id=20, service_id=30))
            for weekday in range(7):
                db.add(
                    ResourceAvailability(
                        resource_id=20,
                        day_of_week=weekday,
                        start_time=time(0, 0),
                        end_time=time(23, 59),
                        slot_duration=30,
                    )
                )
            session = ConversationSession(
                business_id=1,
                channel="web",
                customer_id=10,
                status="active",
                customer_verified_at=datetime.now(timezone.utc),
                verified_phone_hash="c" * 64,
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            )
            db.add(session)
            db.flush()
            turn = ConversationTurn(
                id=str(uuid4()),
                business_id=1,
                session_id=session.id,
                idempotency_key_hash="a" * 64,
                request_hash="b" * 64,
                status="running",
                lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                attempt_count=1,
                fencing_token=1,
                failure_code="execution_started",
            )
            db.add(turn)
            db.commit()
            self.session_id = session.id
            self.turn_id = turn.id

        self.claim = ConversationTurnClaim(
            turn_id=self.turn_id,
            session_id=self.session_id,
            business_id=1,
            fencing_token=1,
            attempt_count=1,
        )

    def tearDown(self):
        self.engine.dispose()

    def _call(self, call_id, name, args):
        return {"id": call_id, "name": name, "args": args, "type": "tool_call"}

    def _book_args(self, *, start_time="10 AM", date_value="2030-01-15", notes="Note"):
        return {
            "resource_id": 20,
            "service_id": 30,
            "appointment_date": date_value,
            "start_time": start_time,
            "special_notes": notes,
        }

    def _persist(self, calls):
        with self.session_factory() as db:
            persist_tool_call_batch(
                db,
                self.claim,
                AIMessage(content="", tool_calls=calls),
            )

    def _operations(self):
        with self.session_factory() as db:
            return db.scalars(
                select(ConversationToolOperation).order_by(
                    ConversationToolOperation.created_at
                )
            ).all()

    def _execute(self, call, callback):
        context = AgentContext(
            db=Session(self.engine),
            business_id=1,
            session_id=self.session_id,
            customer_id=10,
            customer_verified=True,
            verified_phone_hash="c" * 64,
            turn_claim=self.claim,
            operation_session_factory=self.session_factory,
        )
        token = set_context(context)
        try:
            return wrap_tool_call(
                SimpleNamespace(tool_call=call),
                callback,
            )
        finally:
            reset_context(token)
            context.db.close()

    def _recover_claim(self):
        with self.session_factory() as db:
            turn = db.get(ConversationTurn, self.turn_id)
            turn.fencing_token = 2
            db.commit()
        return ConversationTurnClaim(
            turn_id=self.turn_id,
            session_id=self.session_id,
            business_id=1,
            fencing_token=2,
            attempt_count=2,
        )

    def _set_uncertain(self, operation_index=0, **fields):
        with self.session_factory() as db:
            operation = db.scalars(
                select(ConversationToolOperation).order_by(
                    ConversationToolOperation.created_at
                )
            ).all()[operation_index]
            operation.status = "uncertain"
            for key, value in fields.items():
                setattr(operation, key, value)
            db.commit()
            return operation.id

    def test_canonical_equivalent_booking_calls_share_one_operation_and_snapshot(self):
        calls = [
            self._call("book-1", "book_appointment", self._book_args()),
            self._call(
                "book-2",
                "book_appointment",
                self._book_args(
                    start_time="10:00",
                    date_value="January 15, 2030",
                ),
            ),
        ]
        self._persist(calls)

        operations = self._operations()
        self.assertEqual(len(operations), 1)
        operation = operations[0]
        self.assertIsNotNone(operation.business_operation_key)
        self.assertEqual(len(operation.tool_call_refs), 2)
        request_args = operation.canonical_request["request"]["args"]
        self.assertEqual(request_args["appointment_date"], "2030-01-15")
        self.assertEqual(request_args["start_time"], "10:00:00")
        self.assertNotIn("Note", json.dumps(operation.canonical_request))
        self.assertEqual(len(request_args["special_notes_sha256"]), 64)

        executions = []

        def execute(request):
            executions.append(request.tool_call["id"])
            return ToolMessage(
                content=json.dumps(
                    {
                        "success": True,
                        "message": "Appointment booked successfully.",
                        "data": {
                            "appointment_id": 99,
                            "business_id": 1,
                            "customer_id": 10,
                            "resource_id": 20,
                            "appointment_date": "2030-01-15",
                            "start_time": "10:00:00",
                            "end_time": "10:30:00",
                            "status": "BOOKED",
                            "special_notes": "Note",
                        },
                    }
                ),
                tool_call_id=request.tool_call["id"],
                name=request.tool_call["name"],
            )

        first = self._execute(calls[0], execute)
        replay = self._execute(calls[1], execute)
        self.assertEqual(first.status, "success")
        self.assertEqual(replay.status, "success")
        self.assertEqual(executions, ["book-1"])

        replay_payload = json.loads(replay.content)
        self.assertEqual(replay_payload["data"]["appointment_id"], 99)
        self.assertEqual(replay_payload["data"]["service_id"], 30)
        self.assertNotIn("special_notes", replay_payload["data"])
        self.assertNotIn("Note", replay.content)

        with self.session_factory() as db:
            operation = db.scalar(select(ConversationToolOperation))
            self.assertEqual(operation.status, "succeeded")
            self.assertNotIn("special_notes", operation.result_snapshot["data"])
            self.assertNotIn("Note", json.dumps(operation.result_snapshot))
            result_events = db.scalars(
                select(ConversationMessage).where(
                    ConversationMessage.event_type == "tool_result"
                )
            ).all()
        self.assertEqual(len(result_events), 2)

    def test_non_equivalent_booking_calls_create_separate_operations(self):
        calls = [
            self._call("book-1", "book_appointment", self._book_args()),
            self._call(
                "book-2",
                "book_appointment",
                self._book_args(start_time="11 AM"),
            ),
        ]
        self._persist(calls)
        operations = self._operations()
        self.assertEqual(len(operations), 2)
        self.assertNotEqual(
            operations[0].business_operation_key,
            operations[1].business_operation_key,
        )

    def test_create_customer_snapshot_omits_pii(self):
        call = self._call(
            "customer-1",
            "create_customer",
            {
                "name": "Private Name",
                "phone": "+1 (555) 000-0000",
                "email": "private@example.test",
            },
        )
        self._persist([call])
        operation = self._operations()[0]
        self.assertEqual(
            operation.canonical_request["fingerprint"]["args"]["phone_sha256"],
            operation.canonical_request["request"]["args"]["phone_sha256"],
        )

        def execute(request):
            context = get_context()
            return ToolMessage(
                content=json.dumps(
                    {"success": True, "message": "Customer profile is ready."}
                ),
                tool_call_id=request.tool_call["id"],
                name=request.tool_call["name"],
            )

        result = self._execute(call, execute)
        self.assertEqual(result.status, "success")
        with self.session_factory() as db:
            operation = db.scalar(select(ConversationToolOperation))
            snapshot_text = json.dumps(operation.result_snapshot)
        self.assertIn('"customer_id"', snapshot_text)
        self.assertNotIn("Private Name", snapshot_text)
        self.assertNotIn("+15550000000", snapshot_text)
        self.assertNotIn("private@example.test", snapshot_text)

    def test_uncertain_cancel_reconciles_cancelled_post_state(self):
        with self.session_factory() as db:
            appointment = Appointment(
                business_id=1,
                customer_id=10,
                resource_id=20,
                appointment_date=date(2030, 1, 15),
                start_time=time(10, 0),
                end_time=time(10, 30),
                status="CANCELLED",
            )
            db.add(appointment)
            db.commit()
            appointment_id = appointment.id
        call = self._call("cancel-1", "cancel_my_appointment", {"appointment_id": appointment_id})
        self._persist([call])
        self._set_uncertain(
            result_entity_type="appointment",
            result_entity_id=str(appointment_id),
        )

        with self.session_factory() as db:
            recover_pending_tool_operations(db, self._recover_claim())

        with self.session_factory() as db:
            operation = db.scalar(select(ConversationToolOperation))
            self.assertEqual(operation.status, "succeeded")
            self.assertEqual(operation.result_snapshot["data"]["status"], "CANCELLED")
            self.assertEqual(len(db.scalars(select(Appointment)).all()), 1)

    def test_uncertain_cancel_with_booked_state_stays_blocked(self):
        with self.session_factory() as db:
            appointment = Appointment(
                business_id=1,
                customer_id=10,
                resource_id=20,
                appointment_date=date(2030, 1, 15),
                start_time=time(10, 0),
                end_time=time(10, 30),
                status="BOOKED",
            )
            db.add(appointment)
            db.commit()
            appointment_id = appointment.id
        call = self._call("cancel-1", "cancel_my_appointment", {"appointment_id": appointment_id})
        self._persist([call])
        self._set_uncertain(
            result_entity_type="appointment",
            result_entity_id=str(appointment_id),
        )

        with self.session_factory() as db:
            with self.assertRaises(HTTPException) as raised:
                recover_pending_tool_operations(db, self._recover_claim())
        self.assertEqual(raised.exception.status_code, 409)
        with self.session_factory() as db:
            operation = db.scalar(select(ConversationToolOperation))
            turn = db.get(ConversationTurn, self.turn_id)
        self.assertEqual(operation.status, "uncertain")
        self.assertEqual(turn.failure_code, "execution_outcome_unknown")

    def test_uncertain_reschedule_reconciles_expected_schedule(self):
        with self.session_factory() as db:
            appointment = Appointment(
                business_id=1,
                customer_id=10,
                resource_id=20,
                appointment_date=date(2030, 1, 15),
                start_time=time(10, 0),
                end_time=time(10, 30),
                status="BOOKED",
            )
            db.add(appointment)
            db.commit()
            appointment_id = appointment.id
        call = self._call(
            "reschedule-1",
            "reschedule_my_appointment",
            {
                "appointment_id": appointment_id,
                "new_date": "2030-01-16",
                "new_start_time": "11 AM",
            },
        )
        self._persist([call])
        with self.session_factory() as db:
            appointment = db.get(Appointment, appointment_id)
            appointment.appointment_date = date(2030, 1, 16)
            appointment.start_time = time(11, 0)
            appointment.end_time = time(11, 30)
            db.commit()
        self._set_uncertain(
            result_entity_type="appointment",
            result_entity_id=str(appointment_id),
        )

        with self.session_factory() as db:
            recover_pending_tool_operations(db, self._recover_claim())

        with self.session_factory() as db:
            operation = db.scalar(select(ConversationToolOperation))
            self.assertEqual(operation.status, "succeeded")
            self.assertEqual(
                operation.result_snapshot["data"]["start_time"],
                "11:00:00",
            )

    def test_uncertain_raise_ticket_reconciles_content_and_redacts_snapshot(self):
        with self.session_factory() as db:
            ticket = Ticket(
                business_id=1,
                customer_id=10,
                appointment_id=None,
                subject="Login issue",
                description="Cannot login",
                priority="MEDIUM",
                status="OPEN",
            )
            db.add(ticket)
            db.commit()
            ticket_id = ticket.id
        call = self._call(
            "ticket-1",
            "raise_ticket",
            {
                "subject": "Login issue",
                "description": "Cannot login",
                "appointment_id": None,
                "priority": "medium",
            },
        )
        self._persist([call])
        self._set_uncertain(
            result_entity_type="ticket",
            result_entity_id=str(ticket_id),
        )

        with self.session_factory() as db:
            recover_pending_tool_operations(db, self._recover_claim())

        with self.session_factory() as db:
            operation = db.scalar(select(ConversationToolOperation))
            snapshot_text = json.dumps(operation.result_snapshot)
        self.assertEqual(operation.status, "succeeded")
        self.assertEqual(operation.result_snapshot["data"]["priority"], "MEDIUM")
        self.assertNotIn("subject", operation.result_snapshot["data"])
        self.assertNotIn("description", operation.result_snapshot["data"])
        self.assertNotIn("Cannot login", snapshot_text)

    def test_uncertain_raise_ticket_with_different_content_stays_blocked(self):
        with self.session_factory() as db:
            ticket = Ticket(
                business_id=1,
                customer_id=10,
                appointment_id=None,
                subject="Different issue",
                description="Cannot login",
                priority="MEDIUM",
                status="OPEN",
            )
            db.add(ticket)
            db.commit()
            ticket_id = ticket.id
        call = self._call(
            "ticket-1",
            "raise_ticket",
            {
                "subject": "Login issue",
                "description": "Cannot login",
                "appointment_id": None,
                "priority": "medium",
            },
        )
        self._persist([call])
        self._set_uncertain(
            result_entity_type="ticket",
            result_entity_id=str(ticket_id),
        )

        with self.session_factory() as db:
            with self.assertRaises(HTTPException):
                recover_pending_tool_operations(db, self._recover_claim())
        with self.session_factory() as db:
            self.assertEqual(
                db.scalar(select(ConversationToolOperation)).status,
                "uncertain",
            )

    def test_uncertain_book_reconciles_schedule_and_service_linkage(self):
        with self.session_factory() as db:
            appointment = Appointment(
                business_id=1,
                customer_id=10,
                resource_id=20,
                appointment_date=date(2030, 1, 15),
                start_time=time(10, 0),
                end_time=time(10, 30),
                status="BOOKED",
                special_notes="Note",
            )
            db.add(appointment)
            db.commit()
            appointment_id = appointment.id
        call = self._call("book-1", "book_appointment", self._book_args())
        self._persist([call])
        self._set_uncertain(
            result_entity_type="appointment",
            result_entity_id=str(appointment_id),
        )

        with self.session_factory() as db:
            recover_pending_tool_operations(db, self._recover_claim())

        with self.session_factory() as db:
            operation = db.scalar(select(ConversationToolOperation))
            snapshot_text = json.dumps(operation.result_snapshot)
        self.assertEqual(operation.status, "succeeded")
        self.assertEqual(operation.result_snapshot["data"]["service_id"], 30)
        self.assertNotIn("special_notes", operation.result_snapshot["data"])
        self.assertNotIn("Note", snapshot_text)

    def test_uncertain_book_without_service_linkage_stays_blocked(self):
        with self.session_factory() as db:
            appointment = Appointment(
                business_id=1,
                customer_id=10,
                resource_id=20,
                appointment_date=date(2030, 1, 15),
                start_time=time(10, 0),
                end_time=time(10, 30),
                status="BOOKED",
            )
            db.add(appointment)
            db.commit()
            appointment_id = appointment.id
            db.query(ResourceService).delete()
            db.commit()
        call = self._call("book-1", "book_appointment", self._book_args(notes=None))
        self._persist([call])
        self._set_uncertain(
            result_entity_type="appointment",
            result_entity_id=str(appointment_id),
        )

        with self.session_factory() as db:
            with self.assertRaises(HTTPException):
                recover_pending_tool_operations(db, self._recover_claim())
        with self.session_factory() as db:
            self.assertEqual(
                db.scalar(select(ConversationToolOperation)).status,
                "uncertain",
            )

    def test_uncertain_close_ticket_reconciles_closed_state(self):
        with self.session_factory() as db:
            ticket = Ticket(
                business_id=1,
                customer_id=10,
                appointment_id=None,
                subject="Resolved",
                description="Done",
                priority="LOW",
                status="CLOSED",
            )
            db.add(ticket)
            db.commit()
            ticket_id = ticket.id
        call = self._call("close-1", "close_ticket", {"ticket_id": ticket_id})
        self._persist([call])
        self._set_uncertain(
            result_entity_type="ticket",
            result_entity_id=str(ticket_id),
        )

        with self.session_factory() as db:
            recover_pending_tool_operations(db, self._recover_claim())

        with self.session_factory() as db:
            operation = db.scalar(select(ConversationToolOperation))
        self.assertEqual(operation.status, "succeeded")
        self.assertEqual(operation.result_snapshot["data"]["status"], "CLOSED")

    def test_cancel_customer_appointment_rejects_repeat_cancel(self):
        with self.session_factory() as db:
            appointment = Appointment(
                business_id=1,
                customer_id=10,
                resource_id=20,
                appointment_date=date(2030, 1, 15),
                start_time=time(10, 0),
                end_time=time(10, 30),
                status="BOOKED",
            )
            db.add(appointment)
            db.commit()
            appointment_id = appointment.id

        with self.session_factory() as db:
            cancelled = cancel_customer_appointment(
                db,
                business_id=1,
                customer_id=10,
                appointment_id=appointment_id,
            )
            self.assertEqual(cancelled.status, "CANCELLED")
            with self.assertRaises(HTTPException) as raised:
                cancel_customer_appointment(
                    db,
                    business_id=1,
                    customer_id=10,
                    appointment_id=appointment_id,
                )
            self.assertEqual(raised.exception.status_code, 400)
            history_count = len(
                db.scalars(
                    select(AppointmentStatusHistory).where(
                        AppointmentStatusHistory.appointment_id == appointment_id
                    )
                ).all()
            )
        self.assertEqual(history_count, 1)

    def test_reschedule_customer_appointment_updates_target_schedule(self):
        with self.session_factory() as db:
            appointment = Appointment(
                business_id=1,
                customer_id=10,
                resource_id=20,
                appointment_date=date(2030, 1, 15),
                start_time=time(10, 0),
                end_time=time(10, 30),
                status="BOOKED",
            )
            db.add(appointment)
            db.commit()
            appointment_id = appointment.id

        with self.session_factory() as db:
            rescheduled = reschedule_customer_appointment(
                db,
                business_id=1,
                customer_id=10,
                appointment_id=appointment_id,
                new_date=date(2030, 1, 16),
                new_start_time=time(11, 0),
            )
            self.assertEqual(rescheduled.appointment_date, date(2030, 1, 16))
            self.assertEqual(rescheduled.start_time, time(11, 0))
            self.assertEqual(rescheduled.end_time, time(11, 30))
            with self.assertRaises(HTTPException):
                cancel_customer_appointment(
                    db,
                    business_id=1,
                    customer_id=10,
                    appointment_id=999999,
                )

    def test_create_or_attach_verified_customer_replays_existing_phone(self):
        with self.session_factory() as db:
            session = db.get(ConversationSession, self.session_id)
            session.customer_id = None
            session.verified_phone_hash = "d" * 64
            db.commit()

        with self.session_factory() as db:
            first = create_or_attach_verified_customer(
                db,
                business_id=1,
                session_id=self.session_id,
                name="First Name",
                phone="+15550000000",
                email="first@example.test",
                verified_phone_hash="d" * 64,
            )
            second = create_or_attach_verified_customer(
                db,
                business_id=1,
                session_id=self.session_id,
                name="Second Name",
                phone="+15550000000",
                email="second@example.test",
                verified_phone_hash="d" * 64,
            )
            self.assertEqual(first.id, second.id)
            customer_count = len(
                db.scalars(select(Customer).where(Customer.business_id == 1)).all()
            )
        self.assertEqual(customer_count, 1)

    def test_close_ticket_commit_false_does_not_commit(self):
        with self.session_factory() as db:
            ticket = Ticket(
                business_id=1,
                customer_id=10,
                subject="Open",
                description="Still open",
                priority="MEDIUM",
                status="OPEN",
            )
            db.add(ticket)
            db.commit()
            ticket_id = ticket.id

        with self.session_factory() as db:
            db.begin()
            closed = close_ticket(
                db,
                business_id=1,
                ticket_id=ticket_id,
                commit=False,
            )
            self.assertEqual(closed.status, "CLOSED")
            db.rollback()

        with self.session_factory() as db:
            ticket = db.get(Ticket, ticket_id)
            self.assertEqual(ticket.status, "OPEN")

if __name__ == "__main__":
    unittest.main()
