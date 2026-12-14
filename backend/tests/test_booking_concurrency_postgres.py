"""Opt-in PostgreSQL concurrency tests for booking consistency.

Set ``RECEPTIAI_POSTGRES_TEST_URL`` to a PostgreSQL URL whose database is
exactly ``receptiai_test``. Each class creates a uniquely named schema and
never drops or truncates existing data.

``BookingConcurrencyPostgreSQLTests`` applies the same exclusion constraint
DDL as migration ``20261214_11`` so service-layer and constraint-layer
behavior are both exercised. ``BookingMigrationGuardPostgreSQLTests`` uses a
schema without the constraint and drives the real migration module to verify
preflight diagnostics and upgrade/downgrade.
"""

import importlib.util
import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, time
from pathlib import Path
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import HTTPException
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database.base import Base
from app.models.appointment import Appointment
from app.models.appointment_service import AppointmentService
from app.models.appointment_status_history import AppointmentStatusHistory
from app.models.business import Business
from app.models.customer import Customer
from app.models.resource import Resource
from app.models.resource_availability import ResourceAvailability
from app.models.resource_leave import ResourceLeave
from app.models.resource_service import ResourceService
from app.models.service import Service
from app.services.appointment_service import (
    admin_update_appointment,
    cancel_customer_appointment,
    reschedule_customer_appointment,
)
from app.services.booking_service import create_booking


BACKEND_ROOT = Path(__file__).resolve().parents[1]
MIGRATION_PATH = (
    BACKEND_ROOT
    / "migrations"
    / "versions"
    / "20261214_11_booking_overlap_guard.py"
)
SPEC = importlib.util.spec_from_file_location(
    "booking_overlap_guard_migration",
    MIGRATION_PATH,
)
BOOKING_GUARD_MIGRATION = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BOOKING_GUARD_MIGRATION)

APPOINTMENT_DATE = date(2030, 1, 15)

_EXCLUSION_DDL = """
CREATE EXTENSION IF NOT EXISTS btree_gist;
ALTER TABLE appointments
ADD CONSTRAINT excl_appointments_booked_no_overlap
EXCLUDE USING gist (
    business_id WITH =,
    resource_id WITH =,
    tsrange(
        appointment_date + start_time,
        appointment_date + end_time
    ) WITH &&
) WHERE (status = 'BOOKED');
"""


def _postgres_url_or_skip():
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
    return url


class _IsolatedSchemaMixin:
    @classmethod
    def setUpClass(cls):
        url = _postgres_url_or_skip()
        os.environ["DATABASE_URL"] = str(url)
        cls.base_engine = create_engine(url, pool_size=2, max_overflow=0)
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
                pool_size=10,
                max_overflow=10,
            )
            with cls.engine.begin() as connection:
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
                    connection,
                    tables=[
                        Business.__table__,
                        Customer.__table__,
                        Resource.__table__,
                        Service.__table__,
                        ResourceService.__table__,
                        ResourceAvailability.__table__,
                        ResourceLeave.__table__,
                        Appointment.__table__,
                        AppointmentService.__table__,
                        AppointmentStatusHistory.__table__,
                    ],
                )
                cls._after_create_all(connection)
        except Exception:
            cls.base_engine.dispose()
            engine = getattr(cls, "engine", None)
            if engine is not None:
                engine.dispose()
            raise

    @classmethod
    def _after_create_all(cls, connection):
        pass

    @classmethod
    def tearDownClass(cls):
        engine = getattr(cls, "base_engine", None)
        if engine is not None:
            engine.dispose()
        isolated_engine = getattr(cls, "engine", None)
        if isolated_engine is not None:
            isolated_engine.dispose()


class BookingConcurrencyPostgreSQLTests(
    _IsolatedSchemaMixin, unittest.TestCase
):
    @classmethod
    def _after_create_all(cls, connection):
        for statement in _EXCLUSION_DDL.split(";"):
            statement = statement.strip()
            if statement:
                connection.exec_driver_sql(statement)

    def setUp(self):
        self.namespace = uuid4().hex
        self.appointment_date = APPOINTMENT_DATE
        with Session(self.engine) as db:
            self.business = Business(
                slug=f"pg-book-{self.namespace}",
                name=f"PostgreSQL booking {self.namespace[:8]}",
                industry="Testing",
                phone=f"9{self.namespace[:9]}",
                email=f"{self.namespace}@example.test",
            )
            db.add(self.business)
            db.flush()
            self.business_id = self.business.id
            self.customers = [
                Customer(
                    business_id=self.business_id,
                    name=f"Customer {index}",
                    phone=f"+1557{self.namespace[index:index+7]}",
                )
                for index in range(2)
            ]
            db.add_all(self.customers)
            self.resource = Resource(
                business_id=self.business_id,
                name=f"Room {self.namespace[:6]}",
                resource_type="room",
                is_active=True,
            )
            self.resource_two = Resource(
                business_id=self.business_id,
                name=f"Room B {self.namespace[:6]}",
                resource_type="room",
                is_active=True,
            )
            db.add_all([self.resource, self.resource_two])
            db.flush()
            self.resource_id = self.resource.id
            self.resource_two_id = self.resource_two.id
            self.service_short = Service(
                business_id=self.business_id,
                name="Short",
                duration_minutes=30,
                price=50,
                is_active=True,
            )
            self.service_long = Service(
                business_id=self.business_id,
                name="Long",
                duration_minutes=60,
                price=90,
                is_active=True,
            )
            db.add_all([self.service_short, self.service_long])
            db.flush()
            db.add_all(
                [
                    ResourceService(
                        resource_id=self.resource_id,
                        service_id=self.service_short.id,
                    ),
                    ResourceService(
                        resource_id=self.resource_id,
                        service_id=self.service_long.id,
                    ),
                ]
            )
            for weekday in range(7):
                db.add(
                    ResourceAvailability(
                        resource_id=self.resource_id,
                        day_of_week=weekday,
                        start_time=time(0, 0),
                        end_time=time(23, 59),
                        slot_duration=30,
                    )
                )
            db.commit()
            self.customer_ids = [c.id for c in self.customers]
            self.service_ids = {
                "short": self.service_short.id,
                "long": self.service_long.id,
            }

    # -- helpers ---------------------------------------------------------

    def _book(self, db, customer_index, service_key, start, resource_id=None):
        return create_booking(
            db=db,
            business_id=self.business_id,
            customer_id=self.customer_ids[customer_index],
            resource_id=resource_id or self.resource_id,
            service_id=self.service_ids[service_key],
            appointment_date=self.appointment_date,
            start_time=start,
        )

    def _add_appointment(
        self,
        customer_index,
        start,
        end,
        status="BOOKED",
        resource_id=None,
    ):
        with Session(self.engine) as db:
            appointment = Appointment(
                business_id=self.business_id,
                customer_id=self.customer_ids[customer_index],
                resource_id=resource_id or self.resource_id,
                appointment_date=self.appointment_date,
                start_time=start,
                end_time=end,
                status=status,
            )
            db.add(appointment)
            db.commit()
            return appointment.id

    def _appointments(self):
        with Session(self.engine) as db:
            return db.scalars(
                select(Appointment)
                .where(Appointment.business_id == self.business_id)
                .order_by(Appointment.id)
            ).all()

    def _run_pair(self, first, second):
        barrier = threading.Barrier(2)
        outcomes = [None, None]

        def worker(index, fn):
            with Session(self.engine) as db:
                barrier.wait(timeout=20)
                try:
                    outcomes[index] = ("ok", fn(db))
                except Exception as exc:  # noqa: BLE001 - capture for assertions
                    outcomes[index] = ("error", exc)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(worker, 0, first),
                pool.submit(worker, 1, second),
            ]
            for future in futures:
                future.result(timeout=60)
        return outcomes

    def _assert_single_conflict(self, outcomes):
        statuses = sorted(kind for kind, _ in outcomes)
        self.assertEqual(statuses, ["error", "ok"])
        errors = [value for kind, value in outcomes if kind == "error"]
        self.assertIsInstance(errors[0], HTTPException)
        self.assertEqual(errors[0].status_code, 409)

    # -- scenario tests ---------------------------------------------------

    def test_identical_bookings_only_one_commits(self):
        outcomes = self._run_pair(
            lambda db: self._book(db, 0, "short", time(10, 0)),
            lambda db: self._book(db, 1, "short", time(10, 0)),
        )
        self._assert_single_conflict(outcomes)

        appointments = [
            a
            for a in self._appointments()
            if a.status == "BOOKED"
            and a.start_time == time(10, 0)
        ]
        self.assertEqual(len(appointments), 1)
        with Session(self.engine) as db:
            links = db.scalars(
                select(func.count(AppointmentService.id)).where(
                    AppointmentService.appointment_id == appointments[0].id
                )
            ).one()
            history = db.scalars(
                select(func.count(AppointmentStatusHistory.id)).where(
                    AppointmentStatusHistory.appointment_id
                    == appointments[0].id
                )
            ).one()
        self.assertEqual(links, 1)
        self.assertEqual(history, 1)

    def test_overlapping_bookings_with_different_durations_only_one_commits(self):
        # 10:30 + 60min overlaps 10:00-10:30? No: use 10:00 long (10:00-11:00)
        # versus 10:30 short (10:30-11:00) -> overlapping intervals.
        outcomes = self._run_pair(
            lambda db: self._book(db, 0, "long", time(10, 0)),
            lambda db: self._book(db, 1, "short", time(10, 30)),
        )
        self._assert_single_conflict(outcomes)
        booked = [a for a in self._appointments() if a.status == "BOOKED"]
        self.assertEqual(len(booked), 1)

    def test_non_overlapping_bookings_both_commit(self):
        outcomes = self._run_pair(
            lambda db: self._book(db, 0, "short", time(10, 0)),
            lambda db: self._book(db, 1, "short", time(11, 0)),
        )
        self.assertEqual(
            sorted(kind for kind, _ in outcomes), ["ok", "ok"]
        )
        booked = [a for a in self._appointments() if a.status == "BOOKED"]
        self.assertEqual(len(booked), 2)

    def test_concurrent_reschedules_to_same_slot_leave_no_overlap(self):
        first_id = self._add_appointment(0, time(9, 0), time(9, 30))
        second_id = self._add_appointment(1, time(9, 30), time(10, 0))

        def move(appointment_id, customer_index):
            def _move(db):
                return reschedule_customer_appointment(
                    db,
                    business_id=self.business_id,
                    customer_id=self.customer_ids[customer_index],
                    appointment_id=appointment_id,
                    new_date=self.appointment_date,
                    new_start_time=time(10, 0),
                )

            return _move

        outcomes = self._run_pair(
            move(first_id, 0),
            move(second_id, 1),
        )
        self._assert_single_conflict(outcomes)
        booked = [a for a in self._appointments() if a.status == "BOOKED"]
        self.assertEqual(len(booked), 2)
        starts = sorted(a.start_time for a in booked)
        self.assertEqual(starts.count(time(10, 0)), 1)

    def test_reschedule_racing_new_booking_leaves_no_overlap(self):
        moving_id = self._add_appointment(0, time(9, 0), time(9, 30))
        existing = self._add_appointment(1, time(12, 0), time(12, 30))

        outcomes = self._run_pair(
            lambda db: reschedule_customer_appointment(
                db,
                business_id=self.business_id,
                customer_id=self.customer_ids[0],
                appointment_id=moving_id,
                new_date=self.appointment_date,
                new_start_time=time(10, 0),
            ),
            lambda db: self._book(db, 0, "short", time(10, 0)),
        )
        self._assert_single_conflict(outcomes)
        booked = [a for a in self._appointments() if a.status == "BOOKED"]
        # moving_id plus `existing`; at most one occupies 10:00-10:30.
        at_ten = [
            a
            for a in booked
            if a.start_time == time(10, 0)
            and a.end_time == time(10, 30)
        ]
        self.assertLessEqual(len(at_ten), 1)
        self.assertEqual(len(booked), 2)

    def test_cancel_racing_booking_leaves_consistent_state(self):
        target_id = self._add_appointment(0, time(10, 0), time(10, 30))

        outcomes = self._run_pair(
            lambda db: cancel_customer_appointment(
                db,
                business_id=self.business_id,
                customer_id=self.customer_ids[0],
                appointment_id=target_id,
            ),
            lambda db: self._book(db, 1, "short", time(10, 0)),
        )
        kinds = sorted(kind for kind, _ in outcomes)
        # Either the booking saw BOOKED (409) or the cancel committed first.
        self.assertIn(kinds, (["error", "ok"], ["ok", "ok"]))

        with Session(self.engine) as db:
            target = db.get(Appointment, target_id)
        self.assertEqual(target.status, "CANCELLED")

        booked_in_window = [
            a
            for a in self._appointments()
            if a.status == "BOOKED"
            and a.appointment_date == self.appointment_date
            and a.start_time < time(10, 30)
            and a.end_time > time(10, 0)
        ]
        self.assertLessEqual(len(booked_in_window), 1)
        if kinds == ["ok", "ok"]:
            self.assertEqual(len(booked_in_window), 1)

    def test_admin_updates_racing_into_same_slot_leave_no_overlap(self):
        movable_one = self._add_appointment(
            0, time(14, 0), time(14, 30)
        )
        movable_two = self._add_appointment(
            1, time(15, 0), time(15, 30)
        )
        self._add_appointment(0, time(16, 0), time(16, 30))

        def move(appointment_id, customer_index):
            def _move(db):
                return admin_update_appointment(
                    db,
                    appointment_id=appointment_id,
                    business_id=self.business_id,
                    customer_id=self.customer_ids[customer_index],
                    resource_id=self.resource_id,
                    appointment_date=self.appointment_date,
                    start_time=time(17, 0),
                    end_time=time(17, 30),
                    status="BOOKED",
                )

            return _move

        outcomes = self._run_pair(
            move(movable_one, 0),
            move(movable_two, 1),
        )
        self._assert_single_conflict(outcomes)
        booked = [a for a in self._appointments() if a.status == "BOOKED"]
        at_target = [
            a for a in booked if a.start_time == time(17, 0)
        ]
        self.assertEqual(len(at_target), 1)

    def test_admin_transition_to_booked_rejects_overlap(self):
        self._add_appointment(1, time(10, 0), time(10, 30))
        cancelled_id = self._add_appointment(
            0, time(10, 15), time(10, 45), status="CANCELLED"
        )
        with Session(self.engine) as db:
            with self.assertRaises(HTTPException) as raised:
                admin_update_appointment(
                    db,
                    appointment_id=cancelled_id,
                    business_id=self.business_id,
                    customer_id=self.customer_ids[0],
                    resource_id=self.resource_id,
                    appointment_date=self.appointment_date,
                    start_time=time(10, 15),
                    end_time=time(10, 45),
                    status="BOOKED",
                )
        self.assertEqual(raised.exception.status_code, 409)
        appointments = self._appointments()
        cancelled = [a for a in appointments if a.id == cancelled_id][0]
        self.assertEqual(cancelled.status, "CANCELLED")

    def test_exclusion_constraint_rejects_overlapping_direct_insert(self):
        self._add_appointment(0, time(10, 0), time(10, 30))
        with Session(self.engine) as db:
            overlapping = Appointment(
                business_id=self.business_id,
                customer_id=self.customer_ids[1],
                resource_id=self.resource_id,
                appointment_date=self.appointment_date,
                start_time=time(10, 15),
                end_time=time(10, 45),
                status="BOOKED",
            )
            db.add(overlapping)
            with self.assertRaises(IntegrityError):
                db.flush()
            db.rollback()
        booked = [a for a in self._appointments() if a.status == "BOOKED"]
        self.assertEqual(len(booked), 1)

    def test_exclusion_constraint_allows_cancelled_and_other_resource(self):
        self._add_appointment(0, time(10, 0), time(10, 30))
        # CANCELLED overlap is permitted by the partial constraint.
        self._add_appointment(
            1, time(10, 15), time(10, 45), status="CANCELLED"
        )
        # Same window on a different resource is permitted.
        self._add_appointment(
            1, time(10, 0), time(10, 30), resource_id=self.resource_two_id
        )
        booked = [a for a in self._appointments() if a.status == "BOOKED"]
        self.assertEqual(len(booked), 2)

    def test_rolled_back_booking_leaves_no_partial_records(self):
        with Session(self.engine) as db:
            appointment = create_booking(
                db=db,
                business_id=self.business_id,
                customer_id=self.customer_ids[0],
                resource_id=self.resource_id,
                service_id=self.service_ids["short"],
                appointment_date=self.appointment_date,
                start_time=time(10, 0),
                commit=False,
            )
            appointment_id = appointment.id
            db.rollback()

        with Session(self.engine) as db:
            self.assertIsNone(db.get(Appointment, appointment_id))
            links = db.scalar(
                select(func.count(AppointmentService.id)).where(
                    AppointmentService.appointment_id == appointment_id
                )
            )
            history = db.scalar(
                select(func.count(AppointmentStatusHistory.id)).where(
                    AppointmentStatusHistory.appointment_id == appointment_id
                )
            )
            appointments = db.scalar(
                select(func.count(Appointment.id)).where(
                    Appointment.business_id == self.business_id
                )
            )
        self.assertEqual(links, 0)
        self.assertEqual(history, 0)
        self.assertEqual(appointments, 0)


class BookingMigrationGuardPostgreSQLTests(
    _IsolatedSchemaMixin, unittest.TestCase
):
    """Drives migration 20261214_11 against a schema without the constraint."""

    @classmethod
    def _after_create_all(cls, connection):
        # Recreate appointment_services without the model-level unique
        # constraint so the migration exercises its own addition.
        connection.exec_driver_sql("DROP TABLE appointment_services")
        connection.exec_driver_sql(
            """
            CREATE TABLE appointment_services (
                id SERIAL PRIMARY KEY,
                appointment_id INTEGER NOT NULL
                    REFERENCES appointments(id),
                service_id INTEGER NOT NULL
                    REFERENCES services(id)
            )
            """
        )

    def setUp(self):
        self.namespace = uuid4().hex
        with Session(self.engine) as db:
            # Each test owns a fresh business, but the schema is shared;
            # clear appointment rows planted by earlier tests so the
            # migration preflight sees a clean table.
            db.query(AppointmentService).delete()
            db.query(AppointmentStatusHistory).delete()
            db.query(Appointment).delete()
            self.business = Business(
                slug=f"pg-guard-{self.namespace}",
                name=f"PostgreSQL guard {self.namespace[:8]}",
                industry="Testing",
                phone=f"8{self.namespace[:9]}",
                email=f"{self.namespace}@example.test",
            )
            db.add(self.business)
            db.flush()
            self.business_id = self.business.id
            self.customer = Customer(
                business_id=self.business_id,
                name="Guard customer",
                phone=f"+1558{self.namespace[:7]}",
            )
            db.add(self.customer)
            db.flush()
            self.customer_id = self.customer.id
            self.resource = Resource(
                business_id=self.business_id,
                name=f"Guard room {self.namespace[:6]}",
                resource_type="room",
                is_active=True,
            )
            db.add(self.resource)
            db.flush()
            self.resource_id = self.resource.id
            db.commit()

    def _add_appointment(self, start, end, status="BOOKED"):
        with Session(self.engine) as db:
            appointment = Appointment(
                business_id=self.business_id,
                customer_id=self.customer_id,
                resource_id=self.resource_id,
                appointment_date=APPOINTMENT_DATE,
                start_time=start,
                end_time=end,
                status=status,
            )
            db.add(appointment)
            db.commit()
            return appointment.id

    def _run_migration(self, operation):
        with self.engine.begin() as connection:
            context = MigrationContext.configure(connection)
            with Operations.context(context):
                operation()

    def _constraint_names(self, table):
        with self.engine.connect() as connection:
            return {
                row[0]
                for row in connection.execute(
                    text(
                        "SELECT conname FROM pg_constraint "
                        "WHERE conrelid = to_regclass(:table_name)"
                    ),
                    {"table_name": f"{self.test_schema}.{table}"},
                )
            }

    def test_preflight_detects_overlap_without_modifying_data(self):
        first_id = self._add_appointment(time(10, 0), time(10, 30))
        second_id = self._add_appointment(time(10, 15), time(10, 45))

        with self.engine.connect() as connection:
            with self.assertRaises(RuntimeError) as raised:
                BOOKING_GUARD_MIGRATION._run_preflight(connection)
        message = str(raised.exception)
        self.assertIn(str(first_id), message)
        self.assertIn(str(second_id), message)

        with Session(self.engine) as db:
            rows = db.scalars(
                select(Appointment).where(
                    Appointment.business_id == self.business_id
                )
            ).all()
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(a.status == "BOOKED" for a in rows))

    def test_preflight_detects_invalid_interval(self):
        invalid_id = self._add_appointment(time(22, 0), time(6, 0))
        with self.engine.connect() as connection:
            with self.assertRaises(RuntimeError) as raised:
                BOOKING_GUARD_MIGRATION._run_preflight(connection)
        self.assertIn(str(invalid_id), str(raised.exception))
        with Session(self.engine) as db:
            appointment = db.get(Appointment, invalid_id)
        self.assertEqual(appointment.end_time, time(6, 0))

    def test_upgrade_adds_constraints_and_downgrade_removes_them(self):
        appointment_id = self._add_appointment(time(10, 0), time(10, 30))

        self._run_migration(BOOKING_GUARD_MIGRATION.upgrade)
        constraints = self._constraint_names("appointments")
        self.assertIn("excl_appointments_booked_no_overlap", constraints)
        link_constraints = self._constraint_names("appointment_services")
        self.assertIn(
            "uq_appointment_services_appointment_service", link_constraints
        )

        # The constraint now rejects an overlapping direct insert.
        with Session(self.engine) as db:
            overlapping = Appointment(
                business_id=self.business_id,
                customer_id=self.customer_id,
                resource_id=self.resource_id,
                appointment_date=APPOINTMENT_DATE,
                start_time=time(10, 15),
                end_time=time(10, 45),
                status="BOOKED",
            )
            db.add(overlapping)
            with self.assertRaises(IntegrityError):
                db.flush()
            db.rollback()

        self._run_migration(BOOKING_GUARD_MIGRATION.downgrade)
        constraints = self._constraint_names("appointments")
        self.assertNotIn("excl_appointments_booked_no_overlap", constraints)
        link_constraints = self._constraint_names("appointment_services")
        self.assertNotIn(
            "uq_appointment_services_appointment_service", link_constraints
        )

        with Session(self.engine) as db:
            appointment = db.get(Appointment, appointment_id)
        self.assertEqual(appointment.status, "BOOKED")


if __name__ == "__main__":
    unittest.main()
