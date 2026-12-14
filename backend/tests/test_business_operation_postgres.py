"""Opt-in PostgreSQL integration tests for canonical business operations.

Set ``RECEPTIAI_POSTGRES_TEST_URL`` to a PostgreSQL URL whose database is
exactly ``receptiai_test``. Each run creates a uniquely named schema and never
drops or truncates existing data.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta, timezone
import hashlib
import os
import threading
import unittest
from uuid import uuid4

from fastapi import HTTPException
from langchain_core.messages import AIMessage
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from app.database.base import Base
from app.models.appointment import Appointment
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
from app.services.conversation_tool_operation_service import (
    persist_tool_call_batch,
    recover_pending_tool_operations,
)
from app.services.conversation_turn_service import ConversationTurnClaim
from app.services.customer_service import create_or_attach_verified_customer


class BusinessOperationPostgreSQLTests(unittest.TestCase):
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
                if database_name != "receptiai_test" or current_schema != cls.test_schema:
                    raise RuntimeError(
                        "PostgreSQL integration connection did not resolve to its "
                        "isolated test schema."
                    )
            Base.metadata.create_all(
                cls.engine,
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
                    AppointmentStatusHistory.__table__,
                    Ticket.__table__,
                ],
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
        self.now = datetime.now(timezone.utc)
        with Session(self.engine) as db:
            self.business = Business(
                slug=f"pg-op-{self.namespace}",
                name=f"PostgreSQL operations {self.namespace[:8]}",
                industry="Testing",
                phone=f"8{self.namespace[:9]}",
                email=f"{self.namespace}@example.test",
            )
            db.add(self.business)
            db.flush()
            self.business_id = self.business.id
            db.add(BusinessSettings(business_id=self.business_id, timezone="UTC"))
            self.customer = Customer(
                business_id=self.business_id,
                name="Verified PostgreSQL customer",
                phone=f"+1555{self.namespace[:7]}",
            )
            db.add(self.customer)
            db.flush()
            self.customer_id = self.customer.id
            self.session = ConversationSession(
                business_id=self.business_id,
                channel="web",
                customer_id=self.customer_id,
                status="active",
                customer_verified_at=self.now,
                verified_phone_hash=hashlib.sha256(
                    self.customer.phone.encode("utf-8")
                ).hexdigest(),
                expires_at=self.now + timedelta(hours=1),
            )
            db.add(self.session)
            db.flush()
            self.session_id = self.session.id
            self.turn = ConversationTurn(
                id=str(uuid4()),
                business_id=self.business_id,
                session_id=self.session_id,
                idempotency_key_hash=hashlib.sha256(
                    f"{self.namespace}-key".encode("utf-8")
                ).hexdigest(),
                request_hash=hashlib.sha256(
                    f"{self.namespace}-request".encode("utf-8")
                ).hexdigest(),
                status="running",
                lease_expires_at=self.now + timedelta(minutes=5),
                attempt_count=1,
                fencing_token=1,
                failure_code="execution_started",
            )
            db.add(self.turn)
            db.commit()
            self.turn_id = self.turn.id

    def _claim(self, fencing_token=1, attempt_count=1):
        return ConversationTurnClaim(
            turn_id=self.turn_id,
            session_id=self.session_id,
            business_id=self.business_id,
            fencing_token=fencing_token,
            attempt_count=attempt_count,
        )

    def _call(self, call_id, name, args):
        return {"id": call_id, "name": name, "args": args, "type": "tool_call"}

    def _persist(self, calls):
        with Session(self.engine) as db:
            persist_tool_call_batch(
                db,
                self._claim(),
                AIMessage(content="", tool_calls=calls),
            )

    def _operations(self):
        with Session(self.engine) as db:
            return db.scalars(
                select(ConversationToolOperation)
                .where(ConversationToolOperation.turn_id == self.turn_id)
                .order_by(ConversationToolOperation.created_at)
            ).all()

    def _operation(self):
        with Session(self.engine) as db:
            return db.scalar(
                select(ConversationToolOperation).where(
                    ConversationToolOperation.turn_id == self.turn_id
                )
            )

    def _recovery_claim(self):
        with Session(self.engine) as db:
            turn = db.get(ConversationTurn, self.turn_id)
            turn.fencing_token = 2
            db.commit()
        return self._claim(fencing_token=2, attempt_count=2)

    def _set_uncertain(self, **fields):
        with Session(self.engine) as db:
            operation = db.scalar(
                select(ConversationToolOperation).where(
                    ConversationToolOperation.turn_id == self.turn_id
                )
            )
            operation.status = "uncertain"
            for key, value in fields.items():
                setattr(operation, key, value)
            db.commit()

    def _add_appointment(self, status):
        with Session(self.engine) as db:
            resource = Resource(
                business_id=self.business_id,
                name=f"Resource {self.namespace[:6]}",
                resource_type="staff",
                is_active=True,
            )
            db.add(resource)
            db.flush()
            appointment = Appointment(
                business_id=self.business_id,
                customer_id=self.customer_id,
                resource_id=resource.id,
                appointment_date=date(2030, 1, 15),
                start_time=time(10, 0),
                end_time=time(10, 30),
                status=status,
            )
            db.add(appointment)
            db.commit()
            return appointment.id, resource.id

    def test_equivalent_business_operations_dedupe_to_one_ledger_row(self):
        with Session(self.engine) as db:
            service = Service(
                business_id=self.business_id,
                name="Consultation",
                duration_minutes=30,
                price=100,
                is_active=True,
            )
            db.add(service)
            db.flush()
            resource = Resource(
                business_id=self.business_id,
                name=f"Resource {self.namespace[:6]}",
                resource_type="staff",
                is_active=True,
            )
            db.add(resource)
            db.flush()
            db.add(ResourceService(resource_id=resource.id, service_id=service.id))
            db.commit()
            resource_id = resource.id
            service_id = service.id

        calls = [
            self._call(
                "book-1",
                "book_appointment",
                {
                    "resource_id": resource_id,
                    "service_id": service_id,
                    "appointment_date": "2030-01-15",
                    "start_time": "10 AM",
                    "special_notes": "Bring reports",
                },
            ),
            self._call(
                "book-2",
                "book_appointment",
                {
                    "resource_id": resource_id,
                    "service_id": service_id,
                    "appointment_date": "January 15, 2030",
                    "start_time": "10:00",
                    "special_notes": "Bring reports",
                },
            ),
        ]
        self._persist(calls)

        operations = self._operations()
        self.assertEqual(len(operations), 1)
        operation = operations[0]
        self.assertIsNotNone(operation.business_operation_key)
        self.assertIsNotNone(operation.canonical_request)
        self.assertEqual(len(operation.tool_call_refs), 2)
        request_args = operation.canonical_request["request"]["args"]
        self.assertEqual(request_args["appointment_date"], "2030-01-15")
        self.assertEqual(request_args["start_time"], "10:00:00")
        self.assertNotIn("Bring reports", str(operation.canonical_request))

    def test_uncertain_cancel_reconciles_only_cancelled_post_state(self):
        appointment_id, _ = self._add_appointment("CANCELLED")
        self._persist(
            [
                self._call(
                    "cancel-1",
                    "cancel_my_appointment",
                    {"appointment_id": appointment_id},
                )
            ]
        )
        self._set_uncertain(
            result_entity_type="appointment",
            result_entity_id=str(appointment_id),
        )

        with Session(self.engine) as db:
            recover_pending_tool_operations(db, self._recovery_claim())

        operation = self._operation()
        self.assertEqual(operation.status, "succeeded")
        self.assertEqual(
            operation.result_snapshot["data"]["status"], "CANCELLED"
        )
        with Session(self.engine) as db:
            appointment_count = db.scalar(
                select(func.count(Appointment.id)).where(
                    Appointment.business_id == self.business_id
                )
            )
        self.assertEqual(appointment_count, 1)

    def test_uncertain_cancel_with_booked_state_stays_blocked(self):
        appointment_id, _ = self._add_appointment("BOOKED")
        self._persist(
            [
                self._call(
                    "cancel-1",
                    "cancel_my_appointment",
                    {"appointment_id": appointment_id},
                )
            ]
        )
        self._set_uncertain(
            result_entity_type="appointment",
            result_entity_id=str(appointment_id),
        )

        with Session(self.engine) as db:
            with self.assertRaises(HTTPException) as raised:
                recover_pending_tool_operations(db, self._recovery_claim())
        self.assertEqual(raised.exception.status_code, 409)
        operation = self._operation()
        with Session(self.engine) as db:
            turn = db.get(ConversationTurn, self.turn_id)
        self.assertEqual(operation.status, "uncertain")
        self.assertEqual(turn.failure_code, "execution_outcome_unknown")

    def test_postgres_concurrent_customer_create_replays_one_customer(self):
        phone = f"+1556{self.namespace[:7]}"
        phone_hash = hashlib.sha256(phone.encode("utf-8")).hexdigest()
        with Session(self.engine) as db:
            sessions = [
                ConversationSession(
                    business_id=self.business_id,
                    channel="web",
                    status="active",
                    customer_verified_at=self.now,
                    verified_phone_hash=phone_hash,
                    expires_at=self.now + timedelta(hours=1),
                )
                for _ in range(2)
            ]
            db.add_all(sessions)
            db.commit()
            session_ids = [session.id for session in sessions]

        barrier = threading.Barrier(2)

        def create_one(index):
            with Session(self.engine) as db:
                barrier.wait(timeout=10)
                customer = create_or_attach_verified_customer(
                    db,
                    business_id=self.business_id,
                    session_id=session_ids[index],
                    name=f"Concurrent customer {index}",
                    phone=phone,
                    email=f"{self.namespace}-{index}@example.test",
                    verified_phone_hash=phone_hash,
                )
                return customer.id

        with ThreadPoolExecutor(max_workers=2) as pool:
            customer_ids = list(pool.map(create_one, range(2)))

        self.assertEqual(customer_ids[0], customer_ids[1])
        with Session(self.engine) as db:
            matching = db.scalars(
                select(Customer).where(
                    Customer.business_id == self.business_id,
                    Customer.phone == phone,
                )
            ).all()
            attached = db.scalars(
                select(ConversationSession).where(
                    ConversationSession.id.in_(session_ids)
                )
            ).all()
        self.assertEqual(len(matching), 1)
        self.assertEqual({session.customer_id for session in attached}, {customer_ids[0]})
