"""SQLite unit tests for booking concurrency service-layer protections.

These tests verify lock ordering, appointment-service linkage and admin
schedule validation logic. They do NOT verify PostgreSQL row-lock or
exclusion-constraint behavior; that coverage lives in
``test_booking_concurrency_postgres.py``.
"""

import unittest
from datetime import date, time
from types import SimpleNamespace
from unittest import mock

from fastapi import HTTPException
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker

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
from app.services import appointment_service, booking_service
from app.services.appointment_concurrency import validate_appointment_window
from app.services.booking_service import create_booking
from app.services.appointment_service import (
    admin_update_appointment,
    reschedule_customer_appointment,
)
from app.services.conversation_tool_operation_service import (
    _booking_service_linkage_exists,
)


BOOKING_DATE = date(2030, 1, 15)


class BookingConcurrencyUnitTests(unittest.TestCase):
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
        self.session_factory = sessionmaker(
            bind=self.engine,
            expire_on_commit=False,
        )
        with self.session_factory() as db:
            db.add_all(
                [
                    Business(
                        id=1,
                        slug="booking-concurrency",
                        name="Booking Concurrency",
                        industry="Testing",
                        phone="111",
                        email="booking@example.test",
                    ),
                    Customer(
                        id=10,
                        business_id=1,
                        name="Customer One",
                        phone="+15550000001",
                    ),
                    Customer(
                        id=11,
                        business_id=1,
                        name="Customer Two",
                        phone="+15550000002",
                    ),
                    Resource(
                        id=20,
                        business_id=1,
                        name="Room A",
                        resource_type="room",
                        is_active=True,
                    ),
                    Resource(
                        id=21,
                        business_id=1,
                        name="Room B",
                        resource_type="room",
                        is_active=True,
                    ),
                    Service(
                        id=30,
                        business_id=1,
                        name="Short Service",
                        duration_minutes=30,
                        price=50,
                        is_active=True,
                    ),
                    Service(
                        id=31,
                        business_id=1,
                        name="Long Service",
                        duration_minutes=60,
                        price=90,
                        is_active=True,
                    ),
                    Service(
                        id=32,
                        business_id=1,
                        name="Unlinked Service",
                        duration_minutes=15,
                        price=10,
                        is_active=True,
                    ),
                ]
            )
            db.flush()
            for service_id in (30, 31):
                db.add(ResourceService(resource_id=20, service_id=service_id))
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
            db.commit()

    def tearDown(self):
        self.engine.dispose()

    def _book(self, customer_id=10, service_id=30, start=time(10, 0), db=None):
        own = db is None
        session = db or self.session_factory()
        try:
            return create_booking(
                db=session,
                business_id=1,
                customer_id=customer_id,
                resource_id=20,
                service_id=service_id,
                appointment_date=BOOKING_DATE,
                start_time=start,
            )
        finally:
            if own:
                session.close()

    def _add_appointment(self, status="BOOKED", **overrides):
        values = {
            "business_id": 1,
            "customer_id": 10,
            "resource_id": 20,
            "appointment_date": BOOKING_DATE,
            "start_time": time(10, 0),
            "end_time": time(10, 30),
            "status": status,
        }
        values.update(overrides)
        with self.session_factory() as db:
            appointment = Appointment(**values)
            db.add(appointment)
            db.commit()
            return appointment.id

    # -- create_booking linkage and lock ordering -------------------------

    def test_create_booking_persists_service_link_and_history(self):
        appointment = self._book(service_id=31, start=time(9, 0))
        with self.session_factory() as db:
            links = db.scalars(
                select(AppointmentService).where(
                    AppointmentService.appointment_id == appointment.id
                )
            ).all()
            history = db.scalars(
                select(AppointmentStatusHistory).where(
                    AppointmentStatusHistory.appointment_id == appointment.id
                )
            ).all()
        self.assertEqual([link.service_id for link in links], [31])
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0].new_status, "BOOKED")

    def test_create_booking_locks_resource_before_availability_check(self):
        events = []
        real_lock = booking_service.lock_resource_for_update
        real_slots = booking_service.get_available_slots

        def spy_lock(*args, **kwargs):
            events.append("lock_resource")
            return real_lock(*args, **kwargs)

        def spy_slots(*args, **kwargs):
            events.append("available_slots")
            return real_slots(*args, **kwargs)

        with mock.patch.object(
            booking_service, "lock_resource_for_update", spy_lock
        ), mock.patch.object(
            booking_service, "get_available_slots", spy_slots
        ):
            self._book()

        self.assertEqual(events[0], "lock_resource")
        self.assertIn("available_slots", events)
        self.assertLess(
            events.index("lock_resource"),
            events.index("available_slots"),
        )

    def test_overlapping_booking_with_different_duration_is_rejected(self):
        self._book(service_id=30, start=time(10, 0))
        with self.assertRaises(HTTPException) as raised:
            self._book(customer_id=11, service_id=31, start=time(10, 0))
        self.assertEqual(raised.exception.status_code, 409)
        # Adjacent half-open interval remains bookable.
        adjacent = self._book(customer_id=11, service_id=30, start=time(10, 30))
        self.assertIsNotNone(adjacent.id)

    # -- validate_appointment_window --------------------------------------

    def test_validate_appointment_window_overlap_and_boundaries(self):
        self._add_appointment(start_time=time(10, 0), end_time=time(10, 30))
        with self.session_factory() as db:
            with self.assertRaises(HTTPException) as raised:
                validate_appointment_window(
                    db,
                    business_id=1,
                    resource_id=20,
                    appointment_date=BOOKING_DATE,
                    start_time=time(10, 15),
                    end_time=time(10, 45),
                )
            self.assertEqual(raised.exception.status_code, 409)

            # Adjacent interval is allowed.
            validate_appointment_window(
                db,
                business_id=1,
                resource_id=20,
                appointment_date=BOOKING_DATE,
                start_time=time(10, 30),
                end_time=time(11, 0),
            )

            # Overnight/invalid window rejected.
            with self.assertRaises(HTTPException) as raised:
                validate_appointment_window(
                    db,
                    business_id=1,
                    resource_id=20,
                    appointment_date=BOOKING_DATE,
                    start_time=time(22, 0),
                    end_time=time(6, 0),
                )
            self.assertEqual(raised.exception.status_code, 400)

    # -- admin schedule mutation -------------------------------------------

    def _admin_update(self, appointment_id, **overrides):
        values = {
            "business_id": 1,
            "customer_id": 10,
            "resource_id": 20,
            "appointment_date": BOOKING_DATE,
            "start_time": time(12, 0),
            "end_time": time(12, 30),
            "status": "BOOKED",
            "special_notes": None,
        }
        values.update(overrides)
        with self.session_factory() as db:
            return admin_update_appointment(
                db, appointment_id=appointment_id, **values
            )

    def test_admin_update_rejects_overlapping_booked_window(self):
        blocker = self._add_appointment(
            customer_id=11, start_time=time(10, 0), end_time=time(10, 30)
        )
        movable = self._add_appointment(
            customer_id=10, start_time=time(14, 0), end_time=time(14, 30)
        )
        with self.assertRaises(HTTPException) as raised:
            self._admin_update(
                movable,
                start_time=time(10, 15),
                end_time=time(10, 45),
            )
        self.assertEqual(raised.exception.status_code, 409)
        with self.session_factory() as db:
            appointment = db.get(Appointment, movable)
        self.assertEqual(appointment.start_time, time(14, 0))
        self.assertEqual(appointment.status, "BOOKED")

    def test_admin_update_transition_to_booked_rejects_overlap(self):
        self._add_appointment(
            customer_id=11, start_time=time(10, 0), end_time=time(10, 30)
        )
        cancelled = self._add_appointment(
            customer_id=10,
            status="CANCELLED",
            start_time=time(10, 15),
            end_time=time(10, 45),
        )
        with self.assertRaises(HTTPException) as raised:
            self._admin_update(
                cancelled,
                start_time=time(10, 15),
                end_time=time(10, 45),
                status="BOOKED",
            )
        self.assertEqual(raised.exception.status_code, 409)
        with self.session_factory() as db:
            appointment = db.get(Appointment, cancelled)
        self.assertEqual(appointment.status, "CANCELLED")

    def test_admin_update_allows_non_overlapping_and_writes_history(self):
        appointment_id = self._add_appointment(
            customer_id=10, start_time=time(14, 0), end_time=time(14, 30)
        )
        updated = self._admin_update(
            appointment_id,
            start_time=time(15, 0),
            end_time=time(15, 30),
            special_notes="Moved",
        )
        self.assertEqual(updated.start_time, time(15, 0))
        with self.session_factory() as db:
            history = db.scalars(
                select(AppointmentStatusHistory).where(
                    AppointmentStatusHistory.appointment_id == appointment_id
                )
            ).all()
        # Status unchanged -> no new history row.
        self.assertEqual(history, [])

    def test_admin_update_notes_only_change_on_legacy_overlap_allowed(self):
        # Simulate legacy overlapping data inserted directly.
        self._add_appointment(
            customer_id=11, start_time=time(10, 0), end_time=time(10, 30)
        )
        overlapping = self._add_appointment(
            customer_id=10, start_time=time(10, 15), end_time=time(10, 45)
        )
        updated = self._admin_update(
            overlapping,
            start_time=time(10, 15),
            end_time=time(10, 45),
            special_notes="Notes only",
        )
        self.assertEqual(updated.special_notes, "Notes only")

    def test_admin_update_locks_resources_before_validation(self):
        appointment_id = self._add_appointment()
        events = []
        real_lock = appointment_service.lock_resources_for_update
        real_validate = appointment_service.validate_appointment_window

        def spy_lock(*args, **kwargs):
            events.append("lock_resources")
            return real_lock(*args, **kwargs)

        def spy_validate(*args, **kwargs):
            events.append("validate_window")
            return real_validate(*args, **kwargs)

        with mock.patch.object(
            appointment_service, "lock_resources_for_update", spy_lock
        ), mock.patch.object(
            appointment_service, "validate_appointment_window", spy_validate
        ):
            self._admin_update(
                appointment_id,
                resource_id=21,
            )

        self.assertEqual(events[0], "lock_resources")
        self.assertIn("validate_window", events)

    # -- reschedule locking ------------------------------------------------

    def test_reschedule_locks_resource_before_appointment(self):
        appointment_id = self._add_appointment(
            customer_id=10, start_time=time(9, 0), end_time=time(9, 30)
        )
        events = []
        real_lock = appointment_service.lock_resource_for_update
        real_get = appointment_service.get_customer_appointment

        def spy_lock(*args, **kwargs):
            events.append("lock_resource")
            return real_lock(*args, **kwargs)

        def spy_get(*args, **kwargs):
            events.append(
                "appointment_locked" if kwargs.get("for_update") else "discover"
            )
            return real_get(*args, **kwargs)

        with mock.patch.object(
            appointment_service, "lock_resource_for_update", spy_lock
        ), mock.patch.object(
            appointment_service, "get_customer_appointment", spy_get
        ):
            reschedule_customer_appointment(
                self.session_factory(),
                business_id=1,
                customer_id=10,
                appointment_id=appointment_id,
                new_date=BOOKING_DATE,
                new_start_time=time(11, 0),
            )

        self.assertEqual(
            events,
            ["discover", "lock_resource", "appointment_locked"],
        )

    def test_reschedule_rejects_concurrent_resource_change(self):
        appointment_id = self._add_appointment(
            customer_id=10, start_time=time(9, 0), end_time=time(9, 30)
        )
        real_get = appointment_service.get_customer_appointment
        calls = []

        def fake_get(*args, **kwargs):
            calls.append(kwargs.get("for_update"))
            if kwargs.get("for_update"):
                return SimpleNamespace(resource_id=999, status="BOOKED")
            return real_get(*args, **kwargs)

        with mock.patch.object(
            appointment_service, "get_customer_appointment", fake_get
        ):
            with self.assertRaises(HTTPException) as raised:
                reschedule_customer_appointment(
                    self.session_factory(),
                    business_id=1,
                    customer_id=10,
                    appointment_id=appointment_id,
                    new_date=BOOKING_DATE,
                    new_start_time=time(11, 0),
                )
        self.assertEqual(raised.exception.status_code, 409)

    # -- recovery linkage ---------------------------------------------------

    def test_booking_linkage_prefers_appointment_services_row(self):
        appointment_id = self._add_appointment()
        with self.session_factory() as db:
            db.add(
                AppointmentService(
                    appointment_id=appointment_id, service_id=30
                )
            )
            db.commit()
            appointment = db.get(Appointment, appointment_id)
            operation = SimpleNamespace(business_id=1)
            self.assertTrue(
                _booking_service_linkage_exists(db, operation, appointment, 30)
            )
            self.assertFalse(
                _booking_service_linkage_exists(db, operation, appointment, 32)
            )

    def test_booking_linkage_legacy_fallback_uses_resource_services(self):
        appointment_id = self._add_appointment()
        with self.session_factory() as db:
            appointment = db.get(Appointment, appointment_id)
            operation = SimpleNamespace(business_id=1)
            # No appointment_services rows: falls back to resource_services.
            self.assertTrue(
                _booking_service_linkage_exists(db, operation, appointment, 30)
            )
            self.assertFalse(
                _booking_service_linkage_exists(db, operation, appointment, 32)
            )


if __name__ == "__main__":
    unittest.main()
