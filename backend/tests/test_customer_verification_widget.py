from datetime import datetime, timedelta, timezone
import hashlib
import os
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session

from app.database.base import Base
from app.models.business import Business
from app.models.conversation_session import ConversationSession
from app.models.customer import Customer
from app.models.customer_verification_transaction import CustomerVerificationTransaction
from app.services.customer_verification_service import verified_phone_digest
from app.services.customer_verification_widget_service import (
    WIDGET_VERIFICATION_FAILED,
    complete_widget_verification,
    start_widget_verification,
)
from app.services.msg91_client import Msg91ProviderError, Msg91VerificationRejected
from app.schemas.customer_verification import (
    OtpVerifyRequest,
    WidgetVerificationCompleteRequest,
)


TEST_SECRET = "sqlite-widget-verification-test-secret-at-least-32-bytes"
PHONE = "+15551234567"
OTHER_PHONE = "+15550000000"


class FakeMsg91Client:
    def __init__(self, *, phone=None, error=None):
        self.phone = phone
        self.error = error
        self.calls = []

    def verify_access_token(self, access_token):
        self.calls.append(access_token)
        if self.error:
            raise self.error
        return self.phone


class CustomerVerificationWidgetTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite+pysqlite:///:memory:")

        @event.listens_for(self.engine, "connect")
        def enable_foreign_keys(connection, _record):
            cursor = connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        Base.metadata.create_all(self.engine)
        self.now = datetime.now(timezone.utc)
        with Session(self.engine) as db:
            db.add(Business(
                id=1,
                slug="widget-business",
                public_slug="widget-business",
                name="Widget Business",
                industry="Testing",
                phone="111",
                email="widget@example.test",
                verification_status="VERIFIED",
            ))
            db.add(Business(
                id=2,
                slug="widget-business-two",
                public_slug="widget-business-two",
                name="Widget Business Two",
                industry="Testing",
                phone="222",
                email="widget2@example.test",
                verification_status="VERIFIED",
            ))
            db.commit()
            db.add(Customer(id=11, business_id=1, name="Customer", phone=PHONE))
            db.add(Customer(id=12, business_id=1, name="Reassigned Customer", phone=OTHER_PHONE))
            db.add(Customer(id=22, business_id=2, name="Other Business Customer", phone=PHONE))
            db.add_all([
                ConversationSession(
                    id=61,
                    business_id=1,
                    customer_id=None,
                    channel="web",
                    status="active",
                    access_token_hash="a" * 64,
                    channel_identity_hash="b" * 64,
                    active_identity_hash="b" * 64,
                    started_at=self.now,
                    last_activity_at=self.now,
                    expires_at=self.now + timedelta(hours=4),
                ),
                ConversationSession(
                    id=63,
                    business_id=2,
                    customer_id=None,
                    channel="web",
                    status="active",
                    access_token_hash="e" * 64,
                    channel_identity_hash="f" * 64,
                    active_identity_hash="f" * 64,
                    started_at=self.now,
                    last_activity_at=self.now,
                    expires_at=self.now + timedelta(hours=4),
                ),
                ConversationSession(
                    id=62,
                    business_id=1,
                    customer_id=None,
                    channel="web",
                    status="active",
                    access_token_hash="c" * 64,
                    channel_identity_hash="d" * 64,
                    active_identity_hash="d" * 64,
                    started_at=self.now,
                    last_activity_at=self.now,
                    expires_at=self.now + timedelta(hours=4),
                ),
            ])
            db.commit()

    def tearDown(self):
        self.engine.dispose()

    def _start(self, db, *, phone=PHONE, session_id=61, now=None):
        with patch.dict(os.environ, {"OTP_HASH_SECRET": TEST_SECRET}):
            return start_widget_verification(
                db,
                business_id=1,
                session_id=session_id,
                channel="web",
                phone=phone,
                secret=TEST_SECRET,
                client=FakeMsg91Client(),
                now=now or self.now,
            )

    def _complete(self, db, transaction_id, client, *, session_id=61, now=None):
        with patch.dict(os.environ, {"OTP_HASH_SECRET": TEST_SECRET}):
            return complete_widget_verification(
                db,
                business_id=1,
                session_id=session_id,
                channel="web",
                transaction_id=transaction_id,
                access_token="mock-widget-access-token",
                client=client,
                secret=TEST_SECRET,
                now=now or self.now,
            )

    def _transaction(self, db, transaction_id):
        digest = hashlib.sha256(transaction_id.encode("utf-8")).hexdigest()
        return db.get(CustomerVerificationTransaction, digest)

    def test_transaction_persists_only_transaction_and_phone_digests(self):
        with Session(self.engine) as db:
            transaction_id, expires_at = self._start(db)
            transaction = self._transaction(db, transaction_id)

            self.assertIsNotNone(transaction)
            self.assertEqual(transaction.session_id, 61)
            self.assertEqual(transaction.business_id, 1)
            self.assertEqual(transaction.channel, "web")
            self.assertEqual(
                transaction.phone_hash,
                verified_phone_digest(1, "web", PHONE, secret=TEST_SECRET),
            )
            self.assertNotEqual(transaction.transaction_id_hash, transaction_id)
            self.assertEqual(transaction.status, "pending")
            self.assertGreater(expires_at, self.now)
            columns = set(CustomerVerificationTransaction.__table__.columns.keys())
            self.assertNotIn("access_token", columns)
            self.assertNotIn("auth_key", columns)
            self.assertNotIn("otp", columns)
            self.assertNotIn("phone", columns)
            self.assertNotIn(PHONE, repr(transaction))

    def test_new_start_supersedes_prior_pending_transaction(self):
        with Session(self.engine) as db:
            old_id, _ = self._start(db)
            new_id, _ = self._start(db, phone=OTHER_PHONE, now=self.now + timedelta(minutes=2))

            self.assertEqual(self._transaction(db, old_id).status, "superseded")
            self.assertEqual(self._transaction(db, new_id).status, "pending")
            provider = FakeMsg91Client(phone=PHONE)
            with self.assertRaises(HTTPException) as raised:
                self._complete(db, old_id, provider)
            self.assertEqual(raised.exception.detail, WIDGET_VERIFICATION_FAILED)
            self.assertEqual(provider.calls, [])

    def test_successful_provider_identity_consumes_transaction_and_binds_session(self):
        with Session(self.engine) as db:
            transaction_id, _ = self._start(db)
            provider = FakeMsg91Client(phone=PHONE)

            self.assertTrue(self._complete(db, transaction_id, provider))
            session = db.get(ConversationSession, 61)
            self.assertEqual(session.customer_id, 11)
            self.assertEqual(
                session.verified_phone_hash,
                verified_phone_digest(1, "web", PHONE, secret=TEST_SECRET),
            )
            self.assertIsNotNone(session.customer_verified_at)
            self.assertEqual(self._transaction(db, transaction_id).status, "consumed")
            self.assertEqual(provider.calls, ["mock-widget-access-token"])

    def test_provider_rejection_is_terminal_and_does_not_verify_session(self):
        with Session(self.engine) as db:
            transaction_id, _ = self._start(db)
            provider = FakeMsg91Client(error=Msg91VerificationRejected("safe rejection"))

            with self.assertRaises(HTTPException) as raised:
                self._complete(db, transaction_id, provider)
            self.assertEqual(raised.exception.detail, WIDGET_VERIFICATION_FAILED)
            self.assertEqual(self._transaction(db, transaction_id).status, "failed")
            self.assertIsNone(db.get(ConversationSession, 61).customer_verified_at)
            with self.assertRaises(HTTPException):
                self._complete(db, transaction_id, provider)
            self.assertEqual(provider.calls, ["mock-widget-access-token"])

    def test_phone_mismatch_is_terminal_and_does_not_bind_session(self):
        with Session(self.engine) as db:
            transaction_id, _ = self._start(db)
            provider = FakeMsg91Client(phone=OTHER_PHONE)

            with self.assertRaises(HTTPException) as raised:
                self._complete(db, transaction_id, provider)
            self.assertEqual(raised.exception.detail, WIDGET_VERIFICATION_FAILED)
            self.assertEqual(self._transaction(db, transaction_id).status, "failed")
            self.assertIsNone(db.get(ConversationSession, 61).customer_verified_at)

    def test_timeout_or_uncertain_provider_failure_is_terminal(self):
        for phone, provider_error in (
            (PHONE, Msg91ProviderError("safe provider error")),
            (OTHER_PHONE, TimeoutError("uncertain provider result")),
        ):
            with self.subTest(error_type=type(provider_error).__name__):
                with Session(self.engine) as db:
                    transaction_id, _ = self._start(db, phone=phone)
                    provider = FakeMsg91Client(error=provider_error)

                    with self.assertRaises(HTTPException):
                        self._complete(db, transaction_id, provider)
                    self.assertEqual(self._transaction(db, transaction_id).status, "failed")
                    self.assertIsNone(db.get(ConversationSession, 61).customer_verified_at)
                    with self.assertRaises(HTTPException):
                        self._complete(db, transaction_id, provider)
                    self.assertEqual(provider.calls, ["mock-widget-access-token"])

    def test_expired_pending_transaction_becomes_terminal(self):
        with patch.dict(os.environ, {"OTP_TTL_SECONDS": "60"}):
            with Session(self.engine) as db:
                transaction_id, _ = self._start(db)
                provider = FakeMsg91Client(phone=PHONE)
                with self.assertRaises(HTTPException):
                    self._complete(
                        db,
                        transaction_id,
                        provider,
                        now=self.now + timedelta(seconds=61),
                    )
                self.assertEqual(self._transaction(db, transaction_id).status, "expired")
                self.assertEqual(provider.calls, [])

    def test_stuck_verifying_transaction_expires_and_is_never_reopened(self):
        with patch.dict(os.environ, {"OTP_TTL_SECONDS": "60"}):
            with Session(self.engine) as db:
                transaction_id, _ = self._start(db)
                transaction = self._transaction(db, transaction_id)
                transaction.status = "verifying"
                transaction.claimed_at = self.now
                db.commit()

                provider = FakeMsg91Client(phone=PHONE)
                with self.assertRaises(HTTPException):
                    self._complete(db, transaction_id, provider)
                self.assertEqual(self._transaction(db, transaction_id).status, "verifying")

                with self.assertRaises(HTTPException):
                    self._complete(
                        db,
                        transaction_id,
                        provider,
                        now=self.now + timedelta(seconds=61),
                    )
                self.assertEqual(self._transaction(db, transaction_id).status, "expired")
                self.assertEqual(provider.calls, [])

    def test_wrong_session_business_or_channel_cannot_claim_transaction(self):
        with Session(self.engine) as db:
            transaction_id, _ = self._start(db)
            provider = FakeMsg91Client(phone=PHONE)
            for kwargs in (
                {"session_id": 62},
                {"business_id": 2},
                {"channel": "whatsapp"},
            ):
                with self.subTest(kwargs=kwargs):
                    with patch.dict(os.environ, {"OTP_HASH_SECRET": TEST_SECRET}):
                        with self.assertRaises(HTTPException):
                            complete_widget_verification(
                                db,
                                business_id=kwargs.get("business_id", 1),
                                session_id=kwargs.get("session_id", 61),
                                channel=kwargs.get("channel", "web"),
                                transaction_id=transaction_id,
                                access_token="mock-widget-access-token",
                                client=provider,
                                secret=TEST_SECRET,
                                now=self.now,
                            )
            self.assertEqual(self._transaction(db, transaction_id).status, "pending")
            self.assertEqual(provider.calls, [])

    def test_session_already_bound_to_another_phone_cannot_be_rebound(self):
        with Session(self.engine) as db:
            transaction_id, _ = self._start(db)
            session = db.get(ConversationSession, 61)
            session.customer_id = 11
            session.customer_verified_at = self.now
            session.verified_phone_hash = verified_phone_digest(
                1, "web", PHONE, secret=TEST_SECRET
            )
            db.commit()

            # Start rejects a different phone before a transaction can be issued.
            with self.assertRaises(HTTPException):
                self._start(db, phone=OTHER_PHONE, now=self.now + timedelta(minutes=1))
            self.assertEqual(self._transaction(db, transaction_id).status, "pending")

    def test_expired_and_closed_sessions_reject_widget_completion(self):
        with Session(self.engine) as db:
            expired_transaction, _ = self._start(db, session_id=61)
            closed_transaction, _ = self._start(
                db, session_id=62, now=self.now + timedelta(seconds=61)
            )
            expired = db.get(ConversationSession, 61)
            expired.expires_at = self.now - timedelta(seconds=1)
            closed = db.get(ConversationSession, 62)
            closed.status = "closed"
            closed.access_token_hash = None
            closed.active_identity_hash = None
            db.commit()
            provider = FakeMsg91Client(phone=PHONE)
            with self.assertRaises(HTTPException):
                self._complete(db, expired_transaction, provider, session_id=61)
            with self.assertRaises(HTTPException):
                self._complete(db, closed_transaction, provider, session_id=62)
            self.assertEqual(provider.calls, [])
            self.assertEqual(self._transaction(db, expired_transaction).status, "pending")
            self.assertEqual(self._transaction(db, closed_transaction).status, "pending")

    def test_customer_lookup_is_scoped_to_business_with_duplicate_phone(self):
        with Session(self.engine) as db:
            transaction_id, _ = start_widget_verification(
                db, business_id=2, session_id=63, channel="web", phone=PHONE,
                secret=TEST_SECRET, client=FakeMsg91Client(), now=self.now,
            )
            self.assertTrue(complete_widget_verification(
                db, business_id=2, session_id=63, channel="web",
                transaction_id=transaction_id, access_token="mock-token",
                secret=TEST_SECRET, client=FakeMsg91Client(phone=PHONE), now=self.now,
            ))
            self.assertEqual(db.get(ConversationSession, 63).customer_id, 22)
            self.assertIsNone(db.get(ConversationSession, 61).customer_id)

    def test_concurrent_customer_reassignment_during_provider_check_is_rejected(self):
        with Session(self.engine) as db:
            transaction_id, _ = self._start(db)

        class ReassigningClient(FakeMsg91Client):
            def verify_access_token(inner_self, access_token):
                with Session(self.engine) as other_db:
                    session = other_db.get(ConversationSession, 61)
                    session.customer_id = 12
                    session.customer_verified_at = None
                    session.verified_phone_hash = None
                    other_db.commit()
                return PHONE

        with Session(self.engine) as db:
            with self.assertRaises(HTTPException):
                self._complete(db, transaction_id, ReassigningClient())
            self.assertEqual(db.get(ConversationSession, 61).customer_id, 12)
            self.assertIsNone(db.get(ConversationSession, 61).customer_verified_at)
            self.assertEqual(self._transaction(db, transaction_id).status, "failed")

    def test_failed_final_transaction_write_rolls_back_session_verification(self):
        with Session(self.engine) as db:
            transaction_id, _ = self._start(db)

        injected = {"done": False}

        def fail_consumption(_conn, _cursor, statement, parameters, _context, _many):
            normalized = " ".join(statement.lower().split())
            if (
                not injected["done"]
                and "update customer_verification_transactions" in normalized
                and "consumed" in str(parameters).lower()
            ):
                injected["done"] = True
                raise RuntimeError("injected final persistence failure")

        event.listen(self.engine, "before_cursor_execute", fail_consumption)
        try:
            with Session(self.engine) as db:
                with self.assertRaises(HTTPException):
                    self._complete(db, transaction_id, FakeMsg91Client(phone=PHONE))
                self.assertIsNone(db.get(ConversationSession, 61).customer_verified_at)
                self.assertEqual(self._transaction(db, transaction_id).status, "failed")
        finally:
            event.remove(self.engine, "before_cursor_execute", fail_consumption)

    def test_start_rate_limit_prevents_second_local_transaction(self):
        with patch.dict(os.environ, {"OTP_MAX_SENDS_PER_HOUR": "1"}):
            with Session(self.engine) as db:
                self._start(db)
                with self.assertRaises(HTTPException):
                    self._start(db, now=self.now + timedelta(seconds=61))
                rows = db.scalars(select(CustomerVerificationTransaction)).all()
                self.assertEqual(len(rows), 1)

    def test_widget_contract_is_separate_from_local_code_verification(self):
        self.assertEqual(set(OtpVerifyRequest.model_fields), {"phone", "code"})
        self.assertEqual(
            set(WidgetVerificationCompleteRequest.model_fields),
            {"transaction_id", "access_token"},
        )
        with self.assertRaises(ValidationError):
            WidgetVerificationCompleteRequest(
                transaction_id="opaque-id",
                access_token="widget-token",
                session_id=61,
            )

    def test_widget_validation_does_not_reflect_sensitive_submitted_values(self):
        from app.main import app

        path = "/public/businesses/example/customer-verification/widget/verify"
        cases = (
            (
                "oversized access token",
                {
                    "transaction_id": "t1",
                    "access_token": "sensitive-access-token-" + "x" * 8200,
                },
                ("sensitive-access-token-",),
            ),
            (
                "oversized transaction id",
                {
                    "transaction_id": "sensitive-transaction-id-" + "y" * 200,
                    "access_token": "valid-placeholder",
                },
                ("sensitive-transaction-id-",),
            ),
            (
                "wrong access-token type",
                {
                    "transaction_id": "t1",
                    "access_token": {"secret": "sensitive-invalid-token"},
                },
                ("sensitive-invalid-token",),
            ),
            (
                "wrong transaction-id type",
                {
                    "transaction_id": ["sensitive-invalid-transaction"],
                    "access_token": "valid-placeholder",
                },
                ("sensitive-invalid-transaction",),
            ),
            (
                "extra forbidden field",
                {
                    "transaction_id": "t1",
                    "access_token": "valid-placeholder",
                    "customer_id": "sensitive-extra-value",
                },
                ("sensitive-extra-value",),
            ),
            (
                "ordinary missing field",
                {"transaction_id": "t1"},
                (),
            ),
        )

        with patch.dict(
            os.environ,
            {"JWT_SECRET_KEY": "widget-validation-test-secret-with-enough-entropy-123"},
        ):
            with TestClient(app) as client:
                for name, payload, sensitive_values in cases:
                    with self.subTest(case=name):
                        response = client.post(path, json=payload)
                        self.assertEqual(response.status_code, 422)
                        body = response.json()
                        self.assertIsInstance(body["detail"], list)
                        self.assertTrue(body["detail"])
                        for value in sensitive_values:
                            self.assertNotIn(value, response.text)
                        if name == "ordinary missing field":
                            self.assertTrue(
                                any(
                                    error["loc"][-1] == "access_token"
                                    and error["type"] == "missing"
                                    for error in body["detail"]
                                )
                            )
                        elif name == "extra forbidden field":
                            self.assertTrue(
                                any(
                                    error["loc"][-1] == "customer_id"
                                    and error["type"] == "extra_forbidden"
                                    for error in body["detail"]
                                )
                            )

                malformed_body = (
                    '{"transaction_id":"sensitive-transaction-id",'
                    '"access_token":"sensitive-access-token",'
                )
                response = client.post(
                    path,
                    content=malformed_body,
                    headers={"content-type": "application/json"},
                )
                self.assertEqual(response.status_code, 422)
                self.assertIsInstance(response.json()["detail"], list)
                self.assertNotIn("sensitive-transaction-id", response.text)
                self.assertNotIn("sensitive-access-token", response.text)

    def test_validation_handler_returns_json_safe_details_without_exception_objects(self):
        import asyncio
        import json

        from fastapi.exceptions import RequestValidationError
        from starlette.requests import Request

        from app.main import sanitize_widget_validation_errors

        request = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/ordinary/validation",
                "scheme": "http",
                "headers": [],
                "query_string": b"",
                "server": ("testserver", 80),
                "client": ("testclient", 1234),
                "http_version": "1.1",
            }
        )
        error = RequestValidationError(
            [
                {
                    "type": "value_error",
                    "loc": ("body", "name"),
                    "msg": "Value error, invalid name",
                    "input": "invalid",
                    "ctx": {"error": ValueError("internal detail")},
                }
            ]
        )

        response = asyncio.run(sanitize_widget_validation_errors(request, error))
        payload = json.loads(response.body)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(payload["detail"][0]["loc"], ["body", "name"])
        self.assertEqual(payload["detail"][0]["msg"], "Value error, invalid name")
        self.assertNotIn("internal detail", response.body.decode("utf-8"))


if __name__ == "__main__":
    unittest.main()
