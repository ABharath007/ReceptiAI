import hashlib
import os
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.routes.chat import router as chat_router
from app.api.routes.customer_verification import (
    router as customer_verification_router,
)
from app.api.conversation_cookies import (
    browser_identity_cookie_name,
    csrf_cookie_name,
    csrf_token_for_credential,
    new_browser_identity,
    session_credential_cookie_name,
)
from app.config import ConfigurationError, get_conversation_settings
from app.database.base import Base
from app.database.database import get_db
from app.models.business import Business
from app.models.conversation_message import ConversationMessage
from app.models.conversation_session import ConversationSession
from app.models.conversation_turn import ConversationTurn
from app.models.user import User
from app.services.conversation_service import create_conversation_session
from app.services.conversation_turn_service import complete_conversation_turn


ORIGIN = "https://widget.example.test"
TEST_TTL = timedelta(hours=24)


class PublicConversationSessionTests(unittest.TestCase):
    def setUp(self):
        self.settings = patch.dict(
            os.environ,
            {
                "CONVERSATION_SESSION_TTL_HOURS": "24",
                "CONVERSATION_TURN_LEASE_SECONDS": "90",
                "CONVERSATION_TURN_HEARTBEAT_SECONDS": "20",
                "CONVERSATION_TURN_MAX_RECOVERIES": "3",
                "CONVERSATION_COOKIE_PREFIX": "receptiai_test",
                "CONVERSATION_COOKIE_SECURE": "false",
                "CONVERSATION_COOKIE_SAMESITE": "lax",
                "CONVERSATION_COOKIE_PATH": "/",
                "FRONTEND_ALLOWED_ORIGINS": ORIGIN,
            },
        )
        self.settings.start()
        self.engine = create_engine(
            "sqlite+pysqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        with Session(self.engine) as db:
            db.add_all(
                [
                    Business(
                        id=1,
                        slug="clinic-one",
                        public_slug="clinic-one",
                        name="Clinic One",
                        industry="Health",
                        phone="111",
                        email="one@example.test",
                        verification_status="VERIFIED",
                    ),
                    Business(
                        id=2,
                        slug="clinic-two",
                        public_slug="clinic-two",
                        name="Clinic Two",
                        industry="Health",
                        phone="222",
                        email="two@example.test",
                        verification_status="VERIFIED",
                    ),
                ]
            )
            db.commit()

        self.app = FastAPI()
        self.app.include_router(chat_router)
        self.app.include_router(customer_verification_router)

        def override_get_db():
            with Session(self.engine) as db:
                yield db

        self.app.dependency_overrides[get_db] = override_get_db
        self.client = TestClient(self.app)
        self.csrf_tokens = {}

    def tearDown(self):
        self.client.close()
        Base.metadata.drop_all(self.engine)
        self.engine.dispose()
        self.settings.stop()

    def _headers(self, business_slug="clinic-one", *, origin=ORIGIN, csrf=True):
        business_id = {"clinic-one": 1, "clinic-two": 2}[business_slug]
        headers = {"Origin": origin}
        csrf_value = self.csrf_tokens.get(business_id)
        if csrf and csrf_value:
            headers["X-CSRF-Token"] = csrf_value
        return headers

    def _chat(
        self,
        business_slug="clinic-one",
        *,
        origin=ORIGIN,
        csrf=True,
        message="Hello",
        idempotency_key=None,
    ):
        headers = self._headers(business_slug, origin=origin, csrf=csrf)
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        return self.client.post(
            "/chat/",
            json={"business_slug": business_slug, "message": message},
            headers=headers,
        )

    def _complete_mock_turn(self, db, **kwargs):
        session = kwargs["session"]
        complete_conversation_turn(
            db,
            kwargs["turn_claim"],
            response="Hello",
        )
        db.refresh(session)
        return SimpleNamespace(response="Hello")

    def _invoke_chat(
        self,
        business_slug="clinic-one",
        *,
        message="Hello",
        idempotency_key=None,
    ):
        with patch(
            "app.api.routes.chat.orchestrate_conversation",
            side_effect=self._complete_mock_turn,
        ) as orchestrator:
            response = self._chat(
                business_slug,
                message=message,
                idempotency_key=idempotency_key,
            )
        csrf_token = response.headers.get("x-csrf-token")
        if csrf_token:
            business_id = {"clinic-one": 1, "clinic-two": 2}[business_slug]
            self.csrf_tokens[business_id] = csrf_token
        return response, orchestrator

    def _session(self, session_id):
        with Session(self.engine) as db:
            return db.get(ConversationSession, session_id)

    def test_first_chat_creates_website_session_and_returns_credential_only_as_cookie(self):
        self.assertIsNone(self.client.cookies.get(browser_identity_cookie_name()))

        response, orchestrator = self._invoke_chat()

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"response": "Hello"})
        session_id = orchestrator.call_args.kwargs["session"].id
        session = self._session(session_id)
        credential_name = session_credential_cookie_name(session.business_id)
        credential = self.client.cookies.get(credential_name)
        identity = self.client.cookies.get(browser_identity_cookie_name())

        self.assertEqual(session.channel, "website")
        self.assertIsNone(session.customer_id)
        self.assertIsNone(session.customer_verified_at)
        self.assertIsNone(session.verified_phone_hash)
        self.assertTrue(credential)
        self.assertNotEqual(credential, identity)
        self.assertEqual(
            session.access_token_hash,
            hashlib.sha256(credential.encode("ascii")).hexdigest(),
        )
        self.assertIn("HttpOnly", response.headers["set-cookie"])
        self.assertIn("SameSite=lax", response.headers["set-cookie"])
        self.assertIn("Path=/", response.headers["set-cookie"])
        self.assertNotIn("Secure", response.headers["set-cookie"])
        self.assertNotIn(credential, response.text)
        self.assertNotIn("session_id", response.json())
        self.assertTrue(identity)
        self.assertEqual(
            session.channel_identity_hash,
            hashlib.sha256(
                f"receptiai-conversation-identity\0{1}\0website\0{identity}".encode()
            ).hexdigest(),
        )
        csrf_headers = [
            value
            for value in response.headers.get_list("set-cookie")
            if value.startswith(f"{csrf_cookie_name(1)}=")
        ]
        self.assertEqual(len(csrf_headers), 1)
        self.assertIn("HttpOnly", csrf_headers[0])
        self.assertEqual(
            response.headers["x-csrf-token"],
            self.client.cookies.get(csrf_cookie_name(1)),
        )
        with Session(self.engine) as db:
            turn = db.scalar(select(ConversationTurn))
            events = db.scalars(
                select(ConversationMessage).where(
                    ConversationMessage.turn_id == turn.id
                ).order_by(ConversationMessage.sequence_no)
            ).all()
        self.assertEqual(turn.status, "completed")
        self.assertEqual([event.event_type for event in events], [
            "user_message",
            "assistant_message",
        ])
        session_cookie = next(
            value
            for value in response.headers.get_list("set-cookie")
            if value.startswith(f"{credential_name}=")
        )
        self.assertIn("HttpOnly", session_cookie)

    def test_valid_cookie_resumes_same_session_and_slides_expiry(self):
        first_response, first_invoke = self._invoke_chat()
        self.assertEqual(first_response.status_code, 200)
        session_id = first_invoke.call_args.kwargs["session"].id
        prior_expiry = self._session(session_id).expires_at

        second_response, second_invoke = self._invoke_chat()

        self.assertEqual(second_response.status_code, 200)
        self.assertEqual(second_invoke.call_args.kwargs["session"].id, session_id)
        self.assertGreater(self._session(session_id).expires_at, prior_expiry)

    def test_existing_web_session_resumes_with_cookie_and_csrf_token(self):
        identity = new_browser_identity()
        with Session(self.engine) as db:
            session, credential = create_conversation_session(
                db,
                1,
                expires_in=TEST_TTL,
                channel="web",
                channel_identity=identity,
            )
            session_id = session.id
        self.client.cookies.set(
            browser_identity_cookie_name(),
            identity,
            domain="testserver.local",
            path="/",
        )
        self.client.cookies.set(
            session_credential_cookie_name(1),
            credential,
            domain="testserver.local",
            path="/",
        )
        self.client.cookies.set(
            csrf_cookie_name(1),
            csrf_token_for_credential(1, credential),
            domain="testserver.local",
            path="/",
        )
        self.csrf_tokens[1] = csrf_token_for_credential(1, credential)

        response, invoke_agent = self._invoke_chat()

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(invoke_agent.call_args.kwargs["session"].id, session_id)
        self.assertEqual(self._session(session_id).channel, "web")

    def test_expired_session_starts_new_session_without_deleting_old_history(self):
        first_response, first_invoke = self._invoke_chat()
        self.assertEqual(first_response.status_code, 200)
        old_session_id = first_invoke.call_args.kwargs["session"].id
        with Session(self.engine) as db:
            old_session = db.get(ConversationSession, old_session_id)
            next_sequence = (
                db.scalar(
                    select(func.max(ConversationMessage.sequence_no)).where(
                        ConversationMessage.session_id == old_session_id
                    )
                )
                or 0
            ) + 1
            db.add(
                ConversationMessage(
                    session_id=old_session_id,
                    sender="user",
                    message="Keep this history",
                    sequence_no=next_sequence,
                    event_type="user_message",
                )
            )
            old_session.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            db.commit()

        response, invoke_agent = self._invoke_chat()

        self.assertEqual(response.status_code, 200, response.text)
        new_session_id = invoke_agent.call_args.kwargs["session"].id
        self.assertNotEqual(new_session_id, old_session_id)
        self.assertEqual(self._session(old_session_id).status, "expired")
        with Session(self.engine) as db:
            messages = db.scalars(
                select(ConversationMessage).where(
                    ConversationMessage.session_id == old_session_id
                )
            ).all()
        self.assertEqual(
            [message.message for message in messages],
            ["Hello", "Hello", "Keep this history"],
        )

    def test_closed_session_is_not_resumed(self):
        first_response, first_invoke = self._invoke_chat()
        self.assertEqual(first_response.status_code, 200)
        old_session_id = first_invoke.call_args.kwargs["session"].id
        with Session(self.engine) as db:
            session = db.get(ConversationSession, old_session_id)
            session.status = "closed"
            session.access_token_hash = None
            session.active_identity_hash = None
            db.commit()

        response, invoke_agent = self._invoke_chat()

        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotEqual(invoke_agent.call_args.kwargs["session"].id, old_session_id)
        self.assertEqual(self._session(old_session_id).status, "closed")

    def test_business_scoped_cookie_and_browser_identity_do_not_cross_resume(self):
        response_a, invoke_a = self._invoke_chat("clinic-one")
        self.assertEqual(response_a.status_code, 200)
        session_a_id = invoke_a.call_args.kwargs["session"].id
        token_a = self.client.cookies.get(session_credential_cookie_name(1))

        self.client.cookies.set(
            session_credential_cookie_name(2),
            token_a,
            domain="testserver.local",
            path="/",
        )
        csrf_a = self.csrf_tokens[1]
        self.client.cookies.set(
            csrf_cookie_name(2),
            csrf_a,
            domain="testserver.local",
            path="/",
        )
        self.csrf_tokens[2] = csrf_a
        denied = self._chat("clinic-two")
        self.assertEqual(denied.status_code, 403)
        self.client.cookies.delete(
            session_credential_cookie_name(2),
            domain="testserver.local",
            path="/",
        )
        self.client.cookies.delete(
            csrf_cookie_name(2),
            domain="testserver.local",
            path="/",
        )
        self.csrf_tokens.pop(2)
        response_b, invoke_b = self._invoke_chat("clinic-two")

        self.assertEqual(response_b.status_code, 200, response_b.text)
        session_b_id = invoke_b.call_args.kwargs["session"].id
        self.assertNotEqual(session_b_id, session_a_id)
        self.assertEqual(self._session(session_a_id).business_id, 1)
        self.assertEqual(self._session(session_b_id).business_id, 2)

    def test_browser_identity_alone_cannot_authorize_customer_verification(self):
        response = self.client.post(
            "/public/businesses/clinic-one/customer-verification/otp",
            json={"phone": "+15551234567"},
            headers=self._headers(),
        )

        self.assertEqual(response.status_code, 401)

    def test_cookie_authenticated_otp_uses_current_website_session(self):
        chat_response, invoke_agent = self._invoke_chat()
        self.assertEqual(chat_response.status_code, 200)
        session_id = invoke_agent.call_args.kwargs["session"].id

        with patch(
            "app.api.routes.customer_verification.request_customer_otp",
            return_value="Verification request accepted.",
        ) as request_otp:
            response = self.client.post(
                "/public/businesses/clinic-one/customer-verification/otp",
                json={"phone": "+15551234567"},
                headers=self._headers(),
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["message"], "Verification request accepted.")
        request_otp.assert_called_once()
        self.assertEqual(request_otp.call_args.kwargs["business_id"], 1)
        self.assertEqual(request_otp.call_args.kwargs["session_id"], session_id)
        self.assertEqual(request_otp.call_args.kwargs["channel"], "website")

    def test_missing_csrf_token_rejects_verification_without_refreshing_expiry(self):
        chat_response, invoke_agent = self._invoke_chat()
        self.assertEqual(chat_response.status_code, 200)
        session_id = invoke_agent.call_args.kwargs["session"].id
        previous_expiry = self._session(session_id).expires_at

        with patch(
            "app.api.routes.customer_verification.request_customer_otp"
        ) as request_otp:
            response = self.client.post(
                "/public/businesses/clinic-one/customer-verification/otp",
                json={"phone": "+15551234567"},
                headers=self._headers(csrf=False),
            )

        self.assertEqual(response.status_code, 403)
        request_otp.assert_not_called()
        self.assertEqual(self._session(session_id).expires_at, previous_expiry)

    def test_matching_but_forged_csrf_cookie_and_header_are_rejected(self):
        chat_response, invoke_agent = self._invoke_chat()
        self.assertEqual(chat_response.status_code, 200)
        forged_token = "0" * 64
        self.client.cookies.set(
            csrf_cookie_name(1),
            forged_token,
            domain="testserver.local",
            path="/",
        )
        self.csrf_tokens[1] = forged_token

        with patch(
            "app.api.routes.customer_verification.request_customer_otp"
        ) as request_otp:
            response = self.client.post(
                "/public/businesses/clinic-one/customer-verification/otp",
                json={"phone": "+15551234567"},
                headers=self._headers(),
            )

        self.assertEqual(response.status_code, 403)
        request_otp.assert_not_called()

    def test_cookie_authenticated_otp_verification_uses_website_channel(self):
        chat_response, invoke_agent = self._invoke_chat()
        self.assertEqual(chat_response.status_code, 200)
        session_id = invoke_agent.call_args.kwargs["session"].id

        with patch(
            "app.api.routes.customer_verification.verify_customer_otp"
        ) as verify_otp:
            response = self.client.post(
                "/public/businesses/clinic-one/customer-verification/verify",
                json={"phone": "+15551234567", "code": "123456"},
                headers=self._headers(),
            )

        self.assertEqual(response.status_code, 200, response.text)
        verify_otp.assert_called_once()
        self.assertEqual(verify_otp.call_args.kwargs["business_id"], 1)
        self.assertEqual(verify_otp.call_args.kwargs["session_id"], session_id)
        self.assertEqual(verify_otp.call_args.kwargs["channel"], "website")

    def test_origin_guard_rejects_missing_and_untrusted_origins(self):
        missing = self._chat(origin="")
        untrusted = self._chat(origin="https://attacker.example")

        self.assertEqual(missing.status_code, 403)
        self.assertEqual(untrusted.status_code, 403)

    def test_cookie_security_and_72_hour_ttl_are_configurable(self):
        with patch.dict(
            os.environ,
            {
                "CONVERSATION_SESSION_TTL_HOURS": "72",
                "CONVERSATION_COOKIE_SECURE": "true",
                "CONVERSATION_COOKIE_SAMESITE": "none",
            },
        ):
            settings = get_conversation_settings()
            self.assertEqual(settings.session_ttl, timedelta(hours=72))
            self.assertTrue(settings.cookie_secure)

        with patch.dict(
            os.environ,
            {
                "CONVERSATION_COOKIE_SECURE": "false",
                "CONVERSATION_COOKIE_SAMESITE": "none",
            },
        ):
            with self.assertRaises(ConfigurationError):
                get_conversation_settings()

    def test_turn_lease_and_recovery_defaults_are_configurable(self):
        settings = get_conversation_settings()
        self.assertEqual(settings.turn_lease_duration, timedelta(seconds=90))
        self.assertEqual(settings.turn_heartbeat_interval, timedelta(seconds=20))
        self.assertEqual(settings.turn_max_recoveries, 3)

        with patch.dict(
            os.environ,
            {
                "CONVERSATION_TURN_LEASE_SECONDS": "10",
                "CONVERSATION_TURN_HEARTBEAT_SECONDS": "10",
            },
        ):
            with self.assertRaises(ConfigurationError):
                get_conversation_settings()

    def test_completed_idempotency_key_replays_response_without_orchestrator(self):
        with patch(
            "app.api.routes.chat.orchestrate_conversation",
            side_effect=self._complete_mock_turn,
        ) as orchestrator:
            first = self._chat(idempotency_key="public-client-key")
            self.csrf_tokens[1] = first.headers["x-csrf-token"]
            replay = self._chat(idempotency_key="public-client-key")

        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json(), {"response": "Hello"})
        self.assertEqual(replay.headers.get("idempotency-replayed"), "true")
        orchestrator.assert_called_once()

    def test_idempotency_key_content_mismatch_returns_409(self):
        first, _orchestrator = self._invoke_chat(idempotency_key="same-key")
        self.assertEqual(first.status_code, 200)

        mismatch = self._chat(
            message="Different message",
            idempotency_key="same-key",
        )

        self.assertEqual(mismatch.status_code, 409)

    def test_first_chat_failure_still_returns_session_cookies(self):
        with patch(
            "app.api.routes.chat.orchestrate_conversation",
            side_effect=RuntimeError("test-only failure"),
        ):
            response = self._chat(idempotency_key="failed-first-request")

        self.assertEqual(response.status_code, 500)
        self.assertTrue(self.client.cookies.get(browser_identity_cookie_name()))
        self.assertTrue(self.client.cookies.get(session_credential_cookie_name(1)))
        self.assertTrue(self.client.cookies.get(csrf_cookie_name(1)))
        self.assertNotIn("test-only failure", response.text)

    def test_concurrent_first_session_identity_conflict_is_retryable(self):
        identity = new_browser_identity()
        identity_cookie = browser_identity_cookie_name()
        self.client.cookies.set(
            identity_cookie,
            identity,
            domain="testserver.local",
            path="/",
        )
        competing_client = TestClient(self.app)
        competing_client.cookies.set(
            identity_cookie,
            identity,
            domain="testserver.local",
            path="/",
        )
        try:
            with patch(
                "app.api.routes.chat.orchestrate_conversation",
                side_effect=self._complete_mock_turn,
            ) as orchestrator:
                first = self._chat()
                conflict = competing_client.post(
                    "/chat/",
                    json={"business_slug": "clinic-one", "message": "Hello"},
                    headers={"Origin": ORIGIN},
                )
            self.assertEqual(first.status_code, 200, first.text)
            self.assertEqual(conflict.status_code, 409, conflict.text)
            self.assertEqual(conflict.headers.get("retry-after"), "1")
            orchestrator.assert_called_once()
            with Session(self.engine) as db:
                active_sessions = db.scalar(
                    select(func.count()).select_from(ConversationSession).where(
                        ConversationSession.business_id == 1,
                        ConversationSession.status == "active",
                    )
                )
            self.assertEqual(active_sessions, 1)
        finally:
            competing_client.close()

    def test_secure_configuration_marks_session_cookies_secure(self):
        with patch.dict(os.environ, {"CONVERSATION_COOKIE_SECURE": "true"}):
            response, _invoke_agent = self._invoke_chat()

        self.assertEqual(response.status_code, 200)
        self.assertIn("Secure", response.headers["set-cookie"])
        self.assertIn("HttpOnly", response.headers["set-cookie"])

    def test_cookie_authenticated_widget_request_uses_website_channel(self):
        chat_response, invoke_agent = self._invoke_chat()
        self.assertEqual(chat_response.status_code, 200)
        session_id = invoke_agent.call_args.kwargs["session"].id

        with patch(
            "app.api.routes.customer_verification.start_widget_verification",
            return_value=(
                "opaque-widget-transaction",
                datetime.now(timezone.utc) + timedelta(minutes=5),
            ),
        ) as start_widget:
            response = self.client.post(
                "/public/businesses/clinic-one/customer-verification/widget/request",
                json={"phone": "+15551234567"},
                headers=self._headers(),
            )

        self.assertEqual(response.status_code, 200, response.text)
        start_widget.assert_called_once()
        self.assertEqual(start_widget.call_args.kwargs["business_id"], 1)
        self.assertEqual(start_widget.call_args.kwargs["session_id"], session_id)
        self.assertEqual(start_widget.call_args.kwargs["channel"], "website")

    def test_cookie_authenticated_widget_completion_uses_website_channel(self):
        chat_response, invoke_agent = self._invoke_chat()
        self.assertEqual(chat_response.status_code, 200)
        session_id = invoke_agent.call_args.kwargs["session"].id

        with patch(
            "app.api.routes.customer_verification.complete_widget_verification"
        ) as complete_widget:
            response = self.client.post(
                "/public/businesses/clinic-one/customer-verification/widget/verify",
                json={
                    "transaction_id": "opaque-widget-transaction",
                    "access_token": "opaque-widget-access-token",
                },
                headers=self._headers(),
            )

        self.assertEqual(response.status_code, 200, response.text)
        complete_widget.assert_called_once()
        self.assertEqual(complete_widget.call_args.kwargs["business_id"], 1)
        self.assertEqual(complete_widget.call_args.kwargs["session_id"], session_id)
        self.assertEqual(complete_widget.call_args.kwargs["channel"], "website")

    def test_missing_csrf_header_gets_fresh_token_and_retry_resumes_session(self):
        first_response, first_invoke = self._invoke_chat()
        self.assertEqual(first_response.status_code, 200)
        session_id = first_invoke.call_args.kwargs["session"].id
        credential_before = self.client.cookies.get(
            session_credential_cookie_name(1)
        )
        self.csrf_tokens.clear()

        with patch(
            "app.api.routes.chat.orchestrate_conversation",
            side_effect=self._complete_mock_turn,
        ) as orchestrator:
            denied = self._chat()
            self.assertEqual(denied.status_code, 403)
            self.assertEqual(denied.json()["detail"], "CSRF validation failed.")
            orchestrator.assert_not_called()
            fresh_token = denied.headers.get("x-csrf-token")
            self.assertTrue(fresh_token)
            self.assertEqual(
                self.client.cookies.get(session_credential_cookie_name(1)),
                credential_before,
            )

            self.csrf_tokens[1] = fresh_token
            retried = self._chat()

        self.assertEqual(retried.status_code, 200, retried.text)
        orchestrator.assert_called_once()
        self.assertEqual(
            orchestrator.call_args.kwargs["session"].id, session_id
        )

    def test_incorrect_csrf_header_gets_fresh_token_and_retry_succeeds(self):
        first_response, _invoke = self._invoke_chat()
        self.assertEqual(first_response.status_code, 200)
        self.csrf_tokens[1] = "0" * 64

        with patch(
            "app.api.routes.chat.orchestrate_conversation",
            side_effect=self._complete_mock_turn,
        ) as orchestrator:
            denied = self._chat()
            self.assertEqual(denied.status_code, 403)
            orchestrator.assert_not_called()
            fresh_token = denied.headers.get("x-csrf-token")
            self.assertTrue(fresh_token)
            self.assertNotEqual(fresh_token, "0" * 64)

            self.csrf_tokens[1] = fresh_token
            retried = self._chat()

        self.assertEqual(retried.status_code, 200, retried.text)
        orchestrator.assert_called_once()

    def test_csrf_recovery_retry_preserves_idempotency_key_without_duplicate_turn(self):
        first, _invoke = self._invoke_chat(idempotency_key="refresh-key")
        self.assertEqual(first.status_code, 200)
        self.csrf_tokens.clear()

        with patch(
            "app.api.routes.chat.orchestrate_conversation",
            side_effect=self._complete_mock_turn,
        ) as orchestrator:
            denied = self._chat(idempotency_key="refresh-key")
            self.assertEqual(denied.status_code, 403)
            orchestrator.assert_not_called()
            self.csrf_tokens[1] = denied.headers["x-csrf-token"]
            retried = self._chat(idempotency_key="refresh-key")

        self.assertEqual(retried.status_code, 200, retried.text)
        self.assertEqual(retried.json(), {"response": "Hello"})
        self.assertEqual(retried.headers.get("idempotency-replayed"), "true")
        orchestrator.assert_not_called()
        with Session(self.engine) as db:
            turns = db.scalars(select(ConversationTurn)).all()
        self.assertEqual(len(turns), 1)
        self.assertEqual(
            turns[0].idempotency_key_hash,
            hashlib.sha256(b"refresh-key").hexdigest(),
        )

    def test_denied_csrf_request_creates_no_session_or_turn(self):
        first_response, first_invoke = self._invoke_chat()
        self.assertEqual(first_response.status_code, 200)
        session_id = first_invoke.call_args.kwargs["session"].id
        self.csrf_tokens.clear()

        with patch(
            "app.api.routes.chat.orchestrate_conversation",
            side_effect=self._complete_mock_turn,
        ) as orchestrator:
            denied = self._chat()

        self.assertEqual(denied.status_code, 403)
        orchestrator.assert_not_called()
        with Session(self.engine) as db:
            sessions = db.scalars(select(ConversationSession)).all()
            turns = db.scalars(select(ConversationTurn)).all()
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0].id, session_id)
        self.assertEqual(len(turns), 1)

    def test_invalid_origin_receives_no_csrf_token(self):
        first_response, _invoke = self._invoke_chat()
        self.assertEqual(first_response.status_code, 200)
        self.csrf_tokens.clear()

        denied = self._chat(origin="https://attacker.example")

        self.assertEqual(denied.status_code, 403)
        self.assertNotIn("x-csrf-token", denied.headers)

    def test_unknown_credential_receives_no_csrf_token(self):
        forged = "forged-credential-value"
        forged_csrf = "0" * 64
        self.client.cookies.set(
            session_credential_cookie_name(1),
            forged,
            domain="testserver.local",
            path="/",
        )
        self.client.cookies.set(
            csrf_cookie_name(1),
            forged_csrf,
            domain="testserver.local",
            path="/",
        )
        self.csrf_tokens[1] = forged_csrf

        denied = self._chat()

        self.assertEqual(denied.status_code, 403)
        self.assertNotIn("x-csrf-token", denied.headers)
        with Session(self.engine) as db:
            self.assertIsNone(db.scalar(select(ConversationSession)))

    def test_expired_session_credential_receives_no_csrf_token(self):
        first_response, _invoke = self._invoke_chat()
        self.assertEqual(first_response.status_code, 200)
        with Session(self.engine) as db:
            session = db.scalar(select(ConversationSession))
            session.expires_at = datetime.now(timezone.utc) - timedelta(
                seconds=1
            )
            db.commit()
        self.csrf_tokens.clear()

        denied = self._chat()

        self.assertEqual(denied.status_code, 403)
        self.assertNotIn("x-csrf-token", denied.headers)

    def _get_history(self, business_slug="clinic-one", *, origin=ORIGIN):
        return self.client.get(
            "/chat/history",
            params={"business_slug": business_slug},
            headers={"Origin": origin},
        )

    def test_history_returns_own_conversation_in_sequence_order_without_csrf(self):
        first, first_invoke = self._invoke_chat(message="Hello")
        self.assertEqual(first.status_code, 200)
        session_id = first_invoke.call_args.kwargs["session"].id
        second, _second_invoke = self._invoke_chat(message="Book a visit")
        self.assertEqual(second.status_code, 200)
        self.csrf_tokens.clear()

        response = self._get_history()

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(),
            {
                "messages": [
                    {"sender": "user", "message": "Hello", "sequence_no": 1},
                    {"sender": "assistant", "message": "Hello", "sequence_no": 2},
                    {
                        "sender": "user",
                        "message": "Book a visit",
                        "sequence_no": 3,
                    },
                    {"sender": "assistant", "message": "Hello", "sequence_no": 4},
                ]
            },
        )
        for message in response.json()["messages"]:
            self.assertEqual(set(message), {"sender", "message", "sequence_no"})

    def test_history_empty_session_returns_empty_list(self):
        identity = new_browser_identity()
        with Session(self.engine) as db:
            _session, credential = create_conversation_session(
                db,
                1,
                expires_in=TEST_TTL,
                channel="website",
                channel_identity=identity,
            )
        self.client.cookies.set(
            session_credential_cookie_name(1),
            credential,
            domain="testserver.local",
            path="/",
        )

        response = self._get_history()

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"messages": []})

    def test_history_missing_credential_is_rejected(self):
        response = self._get_history()

        self.assertEqual(response.status_code, 401)
        self.assertEqual(
            response.json()["detail"],
            "Conversation authorization is required.",
        )

    def test_history_invalid_credential_is_rejected(self):
        self.client.cookies.set(
            session_credential_cookie_name(1),
            "forged-credential-value",
            domain="testserver.local",
            path="/",
        )

        response = self._get_history()

        self.assertEqual(response.status_code, 404)

    def test_history_expired_session_is_rejected(self):
        first_response, _invoke = self._invoke_chat()
        self.assertEqual(first_response.status_code, 200)
        with Session(self.engine) as db:
            session = db.scalar(select(ConversationSession))
            session.expires_at = datetime.now(timezone.utc) - timedelta(
                seconds=1
            )
            db.commit()

        response = self._get_history()

        self.assertEqual(response.status_code, 404)

    def test_history_closed_session_is_rejected(self):
        first_response, _invoke = self._invoke_chat()
        self.assertEqual(first_response.status_code, 200)
        with Session(self.engine) as db:
            session = db.scalar(select(ConversationSession))
            session.status = "closed"
            session.access_token_hash = None
            session.active_identity_hash = None
            db.commit()

        response = self._get_history()

        self.assertEqual(response.status_code, 404)

    def test_history_credential_from_other_business_is_rejected(self):
        identity = new_browser_identity()
        with Session(self.engine) as db:
            _session, other_credential = create_conversation_session(
                db,
                2,
                expires_in=TEST_TTL,
                channel="website",
                channel_identity=identity,
            )
        self.client.cookies.set(
            session_credential_cookie_name(1),
            other_credential,
            domain="testserver.local",
            path="/",
        )

        cross = self._get_history("clinic-one")
        self.assertEqual(cross.status_code, 404)

        self.client.cookies.delete(
            session_credential_cookie_name(1),
            domain="testserver.local",
            path="/",
        )
        self.client.cookies.set(
            session_credential_cookie_name(2),
            other_credential,
            domain="testserver.local",
            path="/",
        )
        own = self._get_history("clinic-two")
        self.assertEqual(own.status_code, 200, own.text)
        self.assertEqual(own.json(), {"messages": []})

    def test_history_rejects_untrusted_origin(self):
        first_response, _invoke = self._invoke_chat()
        self.assertEqual(first_response.status_code, 200)

        response = self._get_history(origin="https://attacker.example")

        self.assertEqual(response.status_code, 403)

    def test_history_excludes_tool_events_and_internal_metadata(self):
        first_response, first_invoke = self._invoke_chat()
        self.assertEqual(first_response.status_code, 200)
        session_id = first_invoke.call_args.kwargs["session"].id
        with Session(self.engine) as db:
            next_sequence = (
                db.scalar(
                    select(func.max(ConversationMessage.sequence_no)).where(
                        ConversationMessage.session_id == session_id
                    )
                )
                or 0
            ) + 1
            db.add_all(
                [
                    ConversationMessage(
                        session_id=session_id,
                        sender="assistant",
                        message="internal tool call payload",
                        sequence_no=next_sequence,
                        event_type="tool_call",
                        tool_calls=[{"id": "c1", "name": "book", "args": {}}],
                        turn_id="turn-x",
                        tool_name="book_appointment",
                    ),
                    ConversationMessage(
                        session_id=session_id,
                        sender="tool",
                        message="raw tool output with entity ids",
                        sequence_no=next_sequence + 1,
                        event_type="tool_result",
                        tool_call_id="c1",
                        tool_name="book_appointment",
                        turn_id="turn-x",
                    ),
                    ConversationMessage(
                        session_id=session_id,
                        sender="tool",
                        message="tool failure detail",
                        sequence_no=next_sequence + 2,
                        event_type="tool_error",
                        tool_call_id="c2",
                        tool_name="book_appointment",
                    ),
                    ConversationMessage(
                        session_id=session_id,
                        sender="system",
                        message="legacy internal note",
                        sequence_no=next_sequence + 3,
                        event_type="legacy_message",
                    ),
                ]
            )
            db.commit()

        response = self._get_history()

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(),
            {
                "messages": [
                    {"sender": "user", "message": "Hello", "sequence_no": 1},
                    {"sender": "assistant", "message": "Hello", "sequence_no": 2},
                ]
            },
        )

    def test_history_get_creates_no_session_and_preserves_session_state(self):
        first_response, first_invoke = self._invoke_chat()
        self.assertEqual(first_response.status_code, 200)
        session_id = first_invoke.call_args.kwargs["session"].id
        before = self._session(session_id)
        expiry_before = before.expires_at
        activity_before = before.last_activity_at

        response = self._get_history()

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("set-cookie", response.headers)
        with Session(self.engine) as db:
            sessions = db.scalars(select(ConversationSession)).all()
        self.assertEqual(len(sessions), 1)
        after = self._session(session_id)
        self.assertEqual(after.expires_at, expiry_before)
        self.assertEqual(after.last_activity_at, activity_before)
        self.assertEqual(after.status, "active")
