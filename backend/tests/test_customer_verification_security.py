import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session

from app.database.base import Base
from app.models.business import Business
from app.models.customer import Customer
from app.models.conversation_session import ConversationSession
from app.models.customer_verification_challenge import CustomerVerificationChallenge
from app.models.resource import Resource
from app.models.resource_service import ResourceService
from app.models.service import Service
from app.models.appointment import Appointment
from app.models.ticket import Ticket
from app.services.customer_verification_service import (
    GENERIC_OTP_MESSAGE,
    MockOtpDelivery,
    request_customer_otp,
    verify_customer_otp,
)
from app.services.scheduling_service import get_available_slots
from app.services.ticket_service import create_ticket
from app.services.conversation_service import attach_customer_to_conversation, close_conversation_session
from app.ai.context import AgentContext
from app.ai.context_manager import set_context, reset_context
from app.ai.tools import (
    cancel_my_appointment,
    close_ticket,
    find_customer_by_phone,
    list_my_appointments,
    list_my_open_tickets,
)
from app.ai.graph import tools as public_graph_tools
from app.services.customer_verification_service import verified_phone_digest
from app.services.ticket_service import close_ticket as admin_close_ticket


TEST_SECRET = "unit-test-only-secret-that-is-at-least-32-bytes"


class CustomerVerificationSecurityTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite+pysqlite:///:memory:")

        @event.listens_for(self.engine, "connect")
        def enable_foreign_keys(connection, _record):
            cursor = connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        Base.metadata.create_all(self.engine)
        self.now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
        with Session(self.engine) as db:
            db.add_all([
                Business(id=1, slug="one", public_slug="one", name="One", industry="Health", phone="111", email="one@x.test", verification_status="VERIFIED"),
                Business(id=2, slug="two", public_slug="two", name="Two", industry="Health", phone="222", email="two@x.test", verification_status="VERIFIED"),
            ])
            db.commit()
            db.add_all([
                Customer(id=11, business_id=1, name="A", phone="+15551234567"),
                Customer(id=12, business_id=1, name="C", phone="+15550000000"),
                Customer(id=22, business_id=2, name="B", phone="+15557654321"),
                Customer(id=13, business_id=1, name="No Tickets", phone="+15559999999"),
                Resource(id=31, business_id=1, name="R1", resource_type="staff", is_active=True),
                Resource(id=32, business_id=2, name="R2", resource_type="staff", is_active=True),
                Service(id=41, business_id=1, name="S1", duration_minutes=30, price=100, is_active=True),
                Service(id=42, business_id=2, name="S2", duration_minutes=30, price=100, is_active=True),
                Service(id=43, business_id=1, name="Unlinked", duration_minutes=30, price=100, is_active=True),
            ])
            db.commit()
            db.add_all([
                ResourceService(id=51, resource_id=31, service_id=41),
            ])
            db.commit()
            db.add_all([
                ConversationSession(id=61, business_id=1, customer_id=None, channel="web", status="active", access_token_hash="a"*64, channel_identity_hash="b"*64, active_identity_hash="b"*64, started_at=self.now, last_activity_at=self.now, expires_at=self.now+timedelta(hours=1)),
                ConversationSession(id=62, business_id=2, customer_id=None, channel="web", status="active", access_token_hash="c"*64, channel_identity_hash="d"*64, active_identity_hash="d"*64, started_at=self.now, last_activity_at=self.now, expires_at=self.now+timedelta(hours=1)),
            ])
            db.commit()
            db.add_all([
                Appointment(id=71, business_id=1, customer_id=11, resource_id=31, appointment_date=self.now.date(), start_time=self.now.time().replace(tzinfo=None), end_time=(self.now+timedelta(minutes=30)).time().replace(tzinfo=None), status="BOOKED"),
                Appointment(id=72, business_id=1, customer_id=12, resource_id=31, appointment_date=self.now.date(), start_time=self.now.time().replace(tzinfo=None), end_time=(self.now+timedelta(minutes=30)).time().replace(tzinfo=None), status="BOOKED"),
                Appointment(id=73, business_id=2, customer_id=22, resource_id=32, appointment_date=self.now.date(), start_time=self.now.time().replace(tzinfo=None), end_time=(self.now+timedelta(minutes=30)).time().replace(tzinfo=None), status="BOOKED"),
            ])
            db.commit()
            db.add_all([
                Ticket(id=81, business_id=1, customer_id=11, subject="Own open", description="Customer 11 open ticket", status="OPEN", priority="MEDIUM"),
                Ticket(id=82, business_id=1, customer_id=11, subject="Own closed", description="Customer 11 closed ticket", status="CLOSED", priority="LOW"),
                Ticket(id=83, business_id=1, customer_id=12, subject="Other customer", description="Customer 12 open ticket", status="OPEN", priority="HIGH"),
                Ticket(id=84, business_id=2, customer_id=22, subject="Other business", description="Business 2 open ticket", status="OPEN", priority="MEDIUM"),
            ])
            db.commit()

    def tearDown(self):
        self.engine.dispose()

    def _request(self, db, *, session_id=61, phone="+1 (555) 123-4567", now=None, delivery=None):
        return request_customer_otp(
            db, business_id=1, session_id=session_id, channel="web", phone=phone,
            delivery=delivery or MockOtpDelivery(), secret=TEST_SECRET, now=now or self.now,
        )

    def test_request_stores_only_hash_and_does_not_return_otp(self):
        delivery = MockOtpDelivery()
        with Session(self.engine) as db:
            message = self._request(db, delivery=delivery)
            challenge = db.scalar(select(CustomerVerificationChallenge))
            self.assertEqual(message, GENERIC_OTP_MESSAGE)
            self.assertEqual(len(delivery.sent), 1)
            self.assertNotIn(delivery.sent[0][1], message)
            self.assertNotEqual(challenge.otp_hash, delivery.sent[0][1])
            self.assertNotIn("+15551234567", challenge.phone_hash)

    def test_missing_delivery_provider_fails_closed(self):
        with Session(self.engine) as db:
            with self.assertRaises(HTTPException) as error:
                request_customer_otp(db, business_id=1, session_id=61, channel="web", phone="+15551234567", secret=TEST_SECRET, now=self.now)
            self.assertEqual(error.exception.status_code, 503)
            self.assertEqual(db.query(CustomerVerificationChallenge).count(), 0)

    def test_missing_or_weak_hash_secret_fails_closed(self):
        delivery = MockOtpDelivery()
        with Session(self.engine) as db:
            with self.assertRaises(HTTPException) as error:
                request_customer_otp(db, business_id=1, session_id=61, channel="web", phone="+15551234567", delivery=delivery, secret="too-short", now=self.now)
            self.assertEqual(error.exception.status_code, 503)
            self.assertEqual(delivery.sent, [])

    def test_send_rate_limit_applies_across_cooldown_window(self):
        delivery = MockOtpDelivery()
        with patch.dict(os.environ, {"OTP_MAX_SENDS_PER_HOUR": "1"}):
            with Session(self.engine) as db:
                self._request(db, delivery=delivery)
                second = self._request(db, delivery=delivery, now=self.now + timedelta(seconds=61))
                self.assertEqual(second, GENERIC_OTP_MESSAGE)
                self.assertEqual(len(delivery.sent), 1)

    def test_correct_code_verifies_and_is_single_use(self):
        delivery = MockOtpDelivery()
        with Session(self.engine) as db:
            self._request(db, delivery=delivery)
            code = delivery.sent[0][1]
            self.assertTrue(verify_customer_otp(db, business_id=1, session_id=61, channel="web", phone="+15551234567", code=code, secret=TEST_SECRET, now=self.now))
            session = db.get(ConversationSession, 61)
            self.assertEqual(session.customer_id, 11)
            self.assertIsNotNone(session.customer_verified_at)
            self.assertIsNotNone(session.verified_phone_hash)
            with self.assertRaises(HTTPException):
                verify_customer_otp(db, business_id=1, session_id=61, channel="web", phone="+15551234567", code=code, secret=TEST_SECRET, now=self.now)

    def test_wrong_and_expired_codes_fail_without_verification(self):
        delivery = MockOtpDelivery()
        with Session(self.engine) as db:
            self._request(db, delivery=delivery)
            with self.assertRaises(HTTPException):
                verify_customer_otp(db, business_id=1, session_id=61, channel="web", phone="+15551234567", code="000000" if delivery.sent[0][1] != "000000" else "000001", secret=TEST_SECRET, now=self.now)
            with self.assertRaises(HTTPException):
                verify_customer_otp(db, business_id=1, session_id=61, channel="web", phone="+15551234567", code=delivery.sent[0][1], secret=TEST_SECRET, now=self.now+timedelta(minutes=6))
            self.assertIsNone(db.get(ConversationSession, 61).customer_verified_at)

    def test_wrong_business_phone_and_channel_binding_rejected(self):
        delivery = MockOtpDelivery()
        with Session(self.engine) as db:
            self._request(db, delivery=delivery)
            code = delivery.sent[0][1]
            for kwargs in (
                {"business_id": 2, "session_id": 62, "channel": "web", "phone": "+15551234567"},
                {"business_id": 1, "session_id": 61, "channel": "whatsapp", "phone": "+15551234567"},
                {"business_id": 1, "session_id": 61, "channel": "web", "phone": "+15557654321"},
            ):
                with self.assertRaises(HTTPException):
                    verify_customer_otp(db, **kwargs, code=code, secret=TEST_SECRET, now=self.now)

    def test_attempt_limit_and_resend_cooldown(self):
        delivery = MockOtpDelivery()
        with patch.dict(os.environ, {"OTP_MAX_ATTEMPTS": "2"}):
            with Session(self.engine) as db:
                self._request(db, delivery=delivery)
                for bad_code in ("000000", "000001"):
                    if bad_code == delivery.sent[0][1]:
                        bad_code = "000002"
                    with self.assertRaises(HTTPException):
                        verify_customer_otp(db, business_id=1, session_id=61, channel="web", phone="+15551234567", code=bad_code, secret=TEST_SECRET, now=self.now)
                challenge = db.scalar(select(CustomerVerificationChallenge))
                self.assertEqual(challenge.status, "locked")
                self.assertIsNone(db.get(ConversationSession, 61).customer_verified_at)
                self.assertEqual(self._request(db, delivery=delivery), GENERIC_OTP_MESSAGE)
                self.assertEqual(len(delivery.sent), 1)

    def test_expired_or_wrong_business_session_cannot_request_otp(self):
        with Session(self.engine) as db:
            with self.assertRaises(HTTPException):
                self._request(db, session_id=62)
            with self.assertRaises(HTTPException):
                self._request(db, now=self.now+timedelta(hours=2))

    def test_cross_business_resource_and_service_are_rejected(self):
        with Session(self.engine) as db:
            with self.assertRaises(HTTPException):
                get_available_slots(db, business_id=1, resource_id=32, service_id=41, appointment_date=self.now.date())
            with self.assertRaises(HTTPException):
                get_available_slots(db, business_id=1, resource_id=31, service_id=42, appointment_date=self.now.date())
            with self.assertRaises(HTTPException):
                get_available_slots(db, business_id=1, resource_id=31, service_id=43, appointment_date=self.now.date())

    def test_ticket_appointment_must_belong_to_verified_customer(self):
        with Session(self.engine) as db:
            with self.assertRaises(HTTPException):
                create_ticket(db, business_id=1, customer_id=11, subject="x", description="y", appointment_id=72)

    def test_closing_session_clears_verified_identity(self):
        with Session(self.engine) as db:
            session = db.get(ConversationSession, 61)
            session.customer_id = None
            session.customer_verified_at = self.now
            session.verified_phone_hash = "e" * 64
            db.commit()
            closed = close_conversation_session(db, business_id=1, session_id=61, now=self.now + timedelta(minutes=1))
            self.assertEqual(closed.status, "closed")
            self.assertIsNone(closed.customer_verified_at)
            self.assertIsNone(closed.verified_phone_hash)

    def test_customer_reassignment_does_not_transfer_verification(self):
        with Session(self.engine) as db:
            session = db.get(ConversationSession, 61)
            session.customer_id = None
            session.customer_verified_at = self.now
            session.verified_phone_hash = "f" * 64
            db.commit()
            reassigned = attach_customer_to_conversation(db, business_id=1, session_id=61, customer_id=12, now=self.now)
            self.assertEqual(reassigned.customer_id, 12)
            self.assertIsNone(reassigned.customer_verified_at)
            self.assertIsNone(reassigned.verified_phone_hash)

    def test_phone_lookup_does_not_identify_customer_and_private_tools_fail_closed(self):
        with Session(self.engine) as db:
            context = AgentContext(db=db, business_id=1)
            token = set_context(context)
            try:
                lookup = find_customer_by_phone.invoke({"phone": "+15551234567"})
                appointments = list_my_appointments.invoke({})
                self.assertFalse(lookup["success"])
                self.assertIsNone(context.customer_id)
                self.assertFalse(appointments["success"])
                self.assertEqual(db.query(Appointment).count(), 3)
            finally:
                reset_context(token)

    def test_public_graph_tool_registry(self):
        tool_names = [item.name for item in public_graph_tools]
        self.assertIn("close_ticket", tool_names)
        self.assertIn("list_my_open_tickets", tool_names)
        self.assertNotIn("list_open_tickets", tool_names)
        self.assertNotIn("find_customer_by_phone", tool_names)
        self.assertEqual(len(tool_names), len(set(tool_names)))

    def _verify_session(self, db, *, session_id=61, customer_id=11, phone="+15551234567"):
        session = db.get(ConversationSession, session_id)
        session.customer_id = customer_id
        session.customer_verified_at = self.now
        session.verified_phone_hash = verified_phone_digest(1, "web", phone, secret=TEST_SECRET)
        session.expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
        db.commit()
        return session.verified_phone_hash

    def _verified_context(self, db, phone_hash, *, customer_id=11, session_id=61):
        return AgentContext(
            db=db,
            business_id=1,
            customer_id=customer_id,
            session_id=session_id,
            customer_verified=True,
            verified_phone_hash=phone_hash,
        )

    def test_close_ticket_requires_verified_customer(self):
        with Session(self.engine) as db:
            context = AgentContext(db=db, business_id=1)
            token = set_context(context)
            try:
                result = close_ticket.invoke({"ticket_id": 81})
                self.assertFalse(result["success"])
                self.assertEqual(
                    result["message"],
                    "Customer verification is required for this operation.",
                )
            finally:
                reset_context(token)
            self.assertEqual(db.get(Ticket, 81).status, "OPEN")

    def test_verified_customer_closes_only_their_own_ticket(self):
        with Session(self.engine) as db:
            phone_hash = self._verify_session(db)
            context = self._verified_context(db, phone_hash)
            token = set_context(context)
            try:
                own = close_ticket.invoke({"ticket_id": 81})
                self.assertTrue(own["success"])
                self.assertEqual(own["data"]["status"], "CLOSED")

                for ticket_id in (83, 84):
                    result = close_ticket.invoke({"ticket_id": ticket_id})
                    self.assertFalse(result["success"])
                    self.assertEqual(result["message"], "Ticket not found")
            finally:
                reset_context(token)
            self.assertEqual(db.get(Ticket, 81).status, "CLOSED")
            self.assertEqual(db.get(Ticket, 83).status, "OPEN")
            self.assertEqual(db.get(Ticket, 84).status, "OPEN")

    def test_admin_close_ticket_still_closes_any_business_ticket(self):
        with Session(self.engine) as db:
            closed = admin_close_ticket(db, business_id=1, ticket_id=83)
            self.assertEqual(closed.status, "CLOSED")
            self.assertEqual(db.get(Ticket, 83).status, "CLOSED")

    def test_list_my_open_tickets_returns_only_own_open_tickets(self):
        with Session(self.engine) as db:
            phone_hash = self._verify_session(db)
            context = self._verified_context(db, phone_hash)
            token = set_context(context)
            try:
                result = list_my_open_tickets.invoke({})
                self.assertTrue(result["success"])
                tickets = result["data"]["tickets"]
                self.assertEqual(len(tickets), 1)
                self.assertEqual(tickets[0]["ticket_id"], 81)
                self.assertEqual(tickets[0]["status"], "OPEN")
                self.assertIn("subject", tickets[0])
                self.assertIn("priority", tickets[0])
                self.assertIn("created_at", tickets[0])
            finally:
                reset_context(token)

    def test_list_my_open_tickets_scoped_per_customer(self):
        with Session(self.engine) as db:
            phone_hash = self._verify_session(db, customer_id=12, phone="+15550000000")
            context = self._verified_context(db, phone_hash, customer_id=12)
            token = set_context(context)
            try:
                result = list_my_open_tickets.invoke({})
                self.assertTrue(result["success"])
                tickets = result["data"]["tickets"]
                self.assertEqual([t["ticket_id"] for t in tickets], [83])
            finally:
                reset_context(token)

    def test_list_my_open_tickets_empty_state(self):
        with Session(self.engine) as db:
            phone_hash = self._verify_session(db, customer_id=13, phone="+15559999999")
            context = self._verified_context(db, phone_hash, customer_id=13)
            token = set_context(context)
            try:
                result = list_my_open_tickets.invoke({})
                self.assertTrue(result["success"])
                self.assertEqual(result["data"]["tickets"], [])
            finally:
                reset_context(token)

    def test_list_my_open_tickets_requires_verified_customer(self):
        with Session(self.engine) as db:
            context = AgentContext(db=db, business_id=1)
            token = set_context(context)
            try:
                result = list_my_open_tickets.invoke({})
                self.assertFalse(result["success"])
                self.assertEqual(
                    result["message"],
                    "Customer verification is required for this operation.",
                )
            finally:
                reset_context(token)

    def test_verified_customer_can_read_only_the_session_customers_appointments(self):
        with Session(self.engine) as db:
            session = db.get(ConversationSession, 61)
            session.customer_id = 11
            session.customer_verified_at = self.now
            session.verified_phone_hash = verified_phone_digest(1, "web", "+15551234567", secret=TEST_SECRET)
            session.expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
            db.commit()
            context = AgentContext(
                db=db,
                business_id=1,
                customer_id=11,
                session_id=61,
                customer_verified=True,
                verified_phone_hash=session.verified_phone_hash,
            )
            token = set_context(context)
            try:
                result = list_my_appointments.invoke({})
                self.assertTrue(result["success"])
                self.assertEqual(len(result["data"]["appointments"]), 1)
                self.assertEqual(result["data"]["appointments"][0]["appointment_id"], 71)
            finally:
                reset_context(token)

    def test_verified_customer_cannot_cancel_another_customers_or_business_appointment(self):
        with Session(self.engine) as db:
            session = db.get(ConversationSession, 61)
            session.customer_id = 11
            session.customer_verified_at = self.now
            session.verified_phone_hash = verified_phone_digest(1, "web", "+15551234567", secret=TEST_SECRET)
            session.expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
            db.commit()
            context = AgentContext(db=db, business_id=1, customer_id=11, session_id=61, customer_verified=True, verified_phone_hash=session.verified_phone_hash)
            token = set_context(context)
            try:
                for appointment_id in (72, 73):
                    result = cancel_my_appointment.invoke({"appointment_id": appointment_id})
                    self.assertFalse(result["success"])
                    self.assertEqual(result["message"], "Appointment not found")
                self.assertEqual(db.get(Appointment, 72).status, "BOOKED")
                self.assertEqual(db.get(Appointment, 73).status, "BOOKED")
            finally:
                reset_context(token)


if __name__ == "__main__":
    unittest.main()
