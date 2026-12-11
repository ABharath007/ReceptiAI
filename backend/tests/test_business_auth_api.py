import os
import unittest
from datetime import date, time
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.routes.auth import router as auth_router
from app.api.routes.appointment import router as appointment_router
from app.api.routes.business import router as business_router
from app.api.routes.chat import router as chat_router
from app.api.routes.service import router as service_router
from app.api.routes.customer import router as customer_router
from app.api.routes.conversation_session import router as conversation_session_router
from app.database.base import Base
from app.database.database import get_db
from app.models.business import Business
from app.models.business_membership import BusinessMembership
from app.models.appointment import Appointment
from app.models.conversation_session import ConversationSession
from app.models.conversation_message import ConversationMessage
from app.models.conversation_tool_operation import ConversationToolOperation
from app.models.conversation_turn import ConversationTurn
from app.models.customer import Customer
from app.models.resource import Resource
from app.models.user import User
from app.models.service import Service
from app.schemas.chat import ChatRequest
from app.services.business_identity_service import verify_business_for_public_chat
from app.services.conversation_turn_service import complete_conversation_turn


TABLES = [
    Business.__table__,
    User.__table__,
    BusinessMembership.__table__,
    Service.__table__,
    Customer.__table__,
    Resource.__table__,
    Appointment.__table__,
    ConversationSession.__table__,
    ConversationMessage.__table__,
    ConversationTurn.__table__,
    ConversationToolOperation.__table__,
]


class BusinessAuthApiTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine, tables=TABLES)
        self.app = FastAPI()
        self.app.include_router(auth_router)
        self.app.include_router(business_router)
        self.app.include_router(service_router)
        self.app.include_router(customer_router)
        self.app.include_router(conversation_session_router)
        self.app.include_router(appointment_router)
        self.app.include_router(chat_router)

        def override_get_db():
            with Session(self.engine) as db:
                yield db

        self.app.dependency_overrides[get_db] = override_get_db
        self.client = TestClient(self.app)
        self.jwt_env = patch.dict(
            os.environ,
            {
                "JWT_SECRET_KEY": "api-test-jwt-key-with-strong-varied-characters-7391",
                "CONVERSATION_COOKIE_SECURE": "false",
                "FRONTEND_ALLOWED_ORIGINS": "http://testserver",
            },
        )
        self.jwt_env.start()

    def tearDown(self):
        self.jwt_env.stop()
        self.client.close()
        Base.metadata.drop_all(self.engine, tables=TABLES)
        self.engine.dispose()

    def _register_and_login(self, email: str) -> tuple[dict, dict]:
        registered = self.client.post(
            "/auth/register",
            json={"email": email, "password": "a-strong-passphrase"},
        )
        self.assertEqual(registered.status_code, 201, registered.text)
        logged_in = self.client.post(
            "/auth/token",
            json={"email": email, "password": "a-strong-passphrase"},
        )
        self.assertEqual(logged_in.status_code, 200, logged_in.text)
        headers = {"Authorization": f"Bearer {logged_in.json()['access_token']}"}
        return registered.json(), headers

    def test_public_signup_private_business_admin_and_public_slug(self):
        unauthenticated = self.client.get("/businesses/")
        self.assertEqual(unauthenticated.status_code, 401)

        owner, owner_headers = self._register_and_login("owner@example.com")
        attempted_public_claim = self.client.post(
            "/businesses/",
            headers=owner_headers,
            json={
                "name": "Unverified Claim",
                "industry": "Health",
                "phone": "111",
                "email": "claim@example.com",
                "public_slug": "verified-business",
            },
        )
        self.assertEqual(attempted_public_claim.status_code, 422)

        created = self.client.post(
            "/businesses/",
            headers=owner_headers,
            json={
                "name": "North Shore Clinic",
                "industry": "Health",
                "phone": "111",
                "email": "clinic@example.com",
            },
        )
        self.assertEqual(created.status_code, 201, created.text)
        business = created.json()
        self.assertEqual(business["slug"], "north-shore-clinic")

        public_pending = self.client.get(f"/businesses/public/{business['slug']}")
        self.assertEqual(public_pending.status_code, 404)

        with Session(self.engine) as db:
            verify_business_for_public_chat(db, business_id=business["id"])

        public_response = self.client.get(f"/businesses/public/{business['slug']}")
        self.assertEqual(public_response.status_code, 200, public_response.text)
        self.assertEqual(public_response.json(), {
            "slug": "north-shore-clinic",
            "name": "North Shore Clinic",
            "industry": "Health",
        })
        self.assertNotIn("id", public_response.json())

        self.assertEqual(owner["email"], "owner@example.com")

    def test_membership_prevents_cross_business_access(self):
        _, owner_headers = self._register_and_login("owner@example.com")
        outsider, outsider_headers = self._register_and_login("outsider@example.com")
        created = self.client.post(
            "/businesses/",
            headers=owner_headers,
            json={
                "name": "Private Clinic",
                "industry": "Health",
                "phone": "111",
                "email": "clinic@example.com",
            },
        )
        business_id = created.json()["id"]

        denied = self.client.get(
            f"/businesses/{business_id}", headers=outsider_headers
        )
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(self.client.get("/businesses/", headers=outsider_headers).json(), [])
        unauthorized_membership = self.client.post(
            f"/businesses/{business_id}/members",
            headers=outsider_headers,
            json={"email": outsider["email"]},
        )
        self.assertEqual(unauthorized_membership.status_code, 404)

        with Session(self.engine) as db:
            self.assertIsNone(
                db.get(BusinessMembership, (outsider["id"], business_id))
            )

    def test_membership_scopes_service_data_and_protects_other_admin_routers(self):
        _, owner_headers = self._register_and_login("owner@example.com")
        _, outsider_headers = self._register_and_login("outsider@example.com")
        created_business = self.client.post(
            "/businesses/",
            headers=owner_headers,
            json={
                "name": "North Clinic",
                "industry": "Health",
                "phone": "111",
                "email": "clinic@example.com",
            },
        )
        business_id = created_business.json()["id"]
        created_service = self.client.post(
            "/services/",
            headers=owner_headers,
            json={
                "business_id": business_id,
                "name": "Consultation",
                "duration_minutes": 30,
                "price": 100,
            },
        )
        self.assertEqual(created_service.status_code, 200, created_service.text)

        self.assertEqual(self.client.get("/services/").status_code, 401)
        self.assertEqual(self.client.get("/customers/").status_code, 401)
        self.assertEqual(self.client.get("/conversation-sessions/").status_code, 401)
        self.assertEqual(self.client.get("/services/", headers=outsider_headers).json(), [])
        self.assertEqual(
            self.client.get(
                f"/services/{created_service.json()['id']}", headers=outsider_headers
            ).status_code,
            403,
        )

    def test_chat_schema_requires_slug_instead_of_business_id(self):
        request = ChatRequest.model_validate(
            {"business_slug": "north-shore-clinic", "message": "What are your hours?"}
        )
        self.assertEqual(request.business_slug, "north-shore-clinic")
        with self.assertRaises(ValueError):
            ChatRequest.model_validate(
                {"business_id": 1, "message": "What are your hours?"}
            )
        with self.assertRaises(ValueError):
            ChatRequest.model_validate(
                {
                    "business_slug": "north-shore-clinic",
                    "message": "Continue",
                    "session_id": 17,
                }
            )

    def test_public_chat_rejects_same_business_session_id_and_never_returns_one(self):
        _, owner_headers = self._register_and_login("owner@example.com")
        created = self.client.post(
            "/businesses/",
            headers=owner_headers,
            json={
                "name": "Public Clinic",
                "industry": "Health",
                "phone": "111",
                "email": "clinic@example.com",
            },
        )
        slug = created.json()["slug"]
        with Session(self.engine) as db:
            verify_business_for_public_chat(db, business_id=created.json()["id"])
            customer = Customer(
                business_id=created.json()["id"],
                name="Visitor One",
                phone="100",
            )
            db.add(customer)
            db.flush()
            private_session = ConversationSession(
                business_id=created.json()["id"],
                customer_id=customer.id,
            )
            db.add(private_session)
            db.commit()
            private_session_id = private_session.id

        # A second visitor cannot submit a guessable same-tenant database ID.
        with patch(
            "app.api.routes.chat.orchestrate_conversation"
        ) as orchestrator:
            denied = self.client.post(
                "/chat/",
                json={
                    "business_slug": slug,
                    "message": "Continue",
                    "session_id": private_session_id,
                },
                headers={"Origin": "http://testserver"},
            )
            self.assertEqual(denied.status_code, 422)
            orchestrator.assert_not_called()

            def complete_mock_turn(db, **kwargs):
                session = kwargs["session"]
                complete_conversation_turn(
                    db,
                    kwargs["turn_claim"],
                    response="Hello",
                )
                db.refresh(session)
                return SimpleNamespace(response="Hello")

            orchestrator.side_effect = complete_mock_turn
            response = self.client.post(
                "/chat/",
                json={"business_slug": slug, "message": "Hello"},
                headers={"Origin": "http://testserver"},
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json(), {"response": "Hello"})
            orchestrator.assert_called_once()
            self.assertIn("session", orchestrator.call_args.kwargs)

            anonymous_session_id = orchestrator.call_args.kwargs["session"].id
            listed_sessions = self.client.get(
                "/conversation-sessions/",
                headers=owner_headers,
            )
            self.assertEqual(listed_sessions.status_code, 200, listed_sessions.text)
            anonymous_session = next(
                item
                for item in listed_sessions.json()
                if item["id"] == anonymous_session_id
            )
            self.assertIsNone(anonymous_session["customer_id"])

    def test_appointment_update_rejects_foreign_customer_and_resource(self):
        _, owner_headers = self._register_and_login("owner@example.com")
        _, other_headers = self._register_and_login("other@example.com")

        def create_business(headers, name, email):
            result = self.client.post(
                "/businesses/",
                headers=headers,
                json={
                    "name": name,
                    "industry": "Health",
                    "phone": "111",
                    "email": email,
                },
            )
            self.assertEqual(result.status_code, 201, result.text)
            return result.json()["id"]

        business_a = create_business(owner_headers, "Clinic A", "a@example.com")
        business_b = create_business(other_headers, "Clinic B", "b@example.com")

        with Session(self.engine) as db:
            customer_a = Customer(business_id=business_a, name="A", phone="100")
            customer_b = Customer(business_id=business_b, name="B", phone="200")
            resource_a = Resource(
                business_id=business_a, name="Room A", resource_type="room"
            )
            resource_b = Resource(
                business_id=business_b, name="Room B", resource_type="room"
            )
            db.add_all([customer_a, customer_b, resource_a, resource_b])
            db.flush()
            appointment = Appointment(
                business_id=business_a,
                customer_id=customer_a.id,
                resource_id=resource_a.id,
                appointment_date=date(2027, 1, 4),
                start_time=time(9),
                end_time=time(9, 30),
                status="BOOKED",
            )
            db.add(appointment)
            db.commit()
            appointment_id = appointment.id
            customer_a_id, customer_b_id = customer_a.id, customer_b.id
            resource_a_id, resource_b_id = resource_a.id, resource_b.id

        def update_payload(customer_id, resource_id):
            return {
                "business_id": business_a,
                "customer_id": customer_id,
                "resource_id": resource_id,
                "appointment_date": "2027-01-04",
                "start_time": "09:00:00",
                "end_time": "09:30:00",
                "status": "BOOKED",
            }

        foreign_customer = self.client.put(
            f"/appointments/{appointment_id}",
            headers=owner_headers,
            json=update_payload(customer_b_id, resource_a_id),
        )
        self.assertEqual(foreign_customer.status_code, 404)

        foreign_resource = self.client.put(
            f"/appointments/{appointment_id}",
            headers=owner_headers,
            json=update_payload(customer_a_id, resource_b_id),
        )
        self.assertEqual(foreign_resource.status_code, 404)

        with Session(self.engine) as db:
            stored = db.get(Appointment, appointment_id)
            self.assertEqual(stored.business_id, business_a)
            self.assertEqual(stored.customer_id, customer_a_id)
            self.assertEqual(stored.resource_id, resource_a_id)


if __name__ == "__main__":
    unittest.main()
