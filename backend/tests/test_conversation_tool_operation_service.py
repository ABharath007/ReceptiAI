import hashlib
import json
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

from fastapi import HTTPException
from langchain_core.messages import AIMessage, ToolMessage
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker

from app.ai.context import AgentContext
from app.ai.context_manager import get_context, reset_context, set_context
from app.ai.history_codec import decode_history, encode_messages
from app.database.base import Base
from app.models.business import Business
from app.models.conversation_message import ConversationMessage
from app.models.conversation_session import ConversationSession
from app.models.conversation_tool_operation import ConversationToolOperation
from app.models.conversation_turn import ConversationTurn
from app.models.customer import Customer
from app.models.appointment import Appointment
from app.models.ticket import Ticket
from app.ai.tools import close_ticket
from app.services.conversation_tool_operation_service import (
    _canonical_json,
    _history_tool_content,
    _safe_tool_content,
    persist_tool_call_batch,
    recover_pending_tool_operations,
    wrap_tool_call,
)
from app.services.conversation_turn_service import ConversationTurnClaim


class ConversationToolOperationServiceTests(unittest.TestCase):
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
                ConversationTurn.__table__,
                ConversationToolOperation.__table__,
                ConversationMessage.__table__,
                Appointment.__table__,
                Ticket.__table__,
            ],
        )
        self.session_factory = sessionmaker(
            bind=self.engine,
            expire_on_commit=False,
        )
        with self.session_factory() as db:
            db.add(
                Business(
                    id=1,
                    slug="tool-operation-test",
                    name="Tool Operation Test",
                    industry="Testing",
                    phone="111",
                    email="tool@example.test",
                )
            )
            db.flush()
            session = ConversationSession(
                business_id=1,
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

    def _call(self, call_id="provider-call-1"):
        return {
            "id": call_id,
            "name": "create_customer",
            "args": {
                "name": "Private Name",
                "phone": "+15550000000",
                "email": "private@example.test",
            },
            "type": "tool_call",
        }

    def _context(self, claim=None):
        return AgentContext(
            db=Session(self.engine),
            business_id=1,
            session_id=self.session_id,
            turn_claim=claim or self.claim,
            operation_session_factory=self.session_factory,
        )

    def _request(self, call=None):
        return SimpleNamespace(tool_call=call or self._call())

    def _create_customer(self, request, *, succeeded=True):
        context = get_context()
        customer = Customer(
            business_id=1,
            name="Private Name",
            phone="+15550000000",
            email="private@example.test",
        )
        context.db.add(customer)
        context.db.flush()
        return ToolMessage(
            content=json.dumps(
                {
                    "success": succeeded,
                    "data": {"customer_id": customer.id},
                }
            ),
            tool_call_id=request.tool_call["id"],
            name=request.tool_call["name"],
            status="success" if succeeded else "error",
        )

    def _persist_call(self):
        with Session(self.engine) as db:
            persist_tool_call_batch(
                db,
                self.claim,
                AIMessage(content="", tool_calls=[self._call()]),
            )

    def _execute(self, *, claim=None, callback=None, request=None):
        context = self._context(claim)
        token = set_context(context)
        try:
            return wrap_tool_call(
                request or self._request(),
                callback or (lambda req: self._create_customer(req)),
            )
        finally:
            reset_context(token)
            context.db.close()

    def test_persists_redacted_call_and_replays_completed_operation(self):
        self._persist_call()
        with Session(self.engine) as db:
            operation = db.scalar(select(ConversationToolOperation))
            event = db.scalar(
                select(ConversationMessage).where(
                    ConversationMessage.event_type == "tool_call"
                )
            )
            expected_hash = hashlib.sha256(
                json.dumps(
                    self._call()["args"],
                    ensure_ascii=False,
                    allow_nan=False,
                    separators=(",", ":"),
                    sort_keys=True,
                ).encode("utf-8")
            ).hexdigest()
            self.assertEqual(operation.argument_hash, expected_hash)
            self.assertEqual(event.tool_calls[0]["args"], {})

        executions = []

        def execute(request):
            executions.append(request.tool_call["id"])
            return self._create_customer(request)

        first = self._execute(callback=execute)
        replay = self._execute(callback=execute)
        self.assertEqual(first.status, "success")
        self.assertEqual(replay.status, "success")
        self.assertEqual(executions, ["provider-call-1"])

        with Session(self.engine) as db:
            operation = db.scalar(select(ConversationToolOperation))
            events = db.scalars(
                select(ConversationMessage).order_by(ConversationMessage.sequence_no)
            ).all()
            customer_count = len(db.scalars(select(Customer)).all())
            self.assertEqual(operation.status, "succeeded")
            self.assertEqual(customer_count, 1)
            self.assertEqual(
                [row.event_type for row in events],
                ["tool_call", "tool_result"],
            )
            self.assertEqual(decode_history(events)[-1].tool_call_id, "provider-call-1")

    def test_stale_fencing_token_cannot_execute_business_mutation(self):
        self._persist_call()
        with Session(self.engine) as db:
            turn = db.get(ConversationTurn, self.turn_id)
            turn.fencing_token = 2
            db.commit()

        executions = []
        with self.assertRaises(HTTPException):
            self._execute(
                callback=lambda request: executions.append(request) or self._create_customer(request)
            )
        self.assertEqual(executions, [])
        with Session(self.engine) as db:
            self.assertEqual(len(db.scalars(select(Customer)).all()), 0)
            operation = db.scalar(select(ConversationToolOperation))
            self.assertEqual(operation.status, "pending")

    def test_rolled_back_operation_does_not_update_parent_context(self):
        self._persist_call()
        context = self._context()

        def expire_lease_during_execution(request):
            operation_context = get_context()
            operation_context.customer_id = 123
            turn = operation_context.db.get(ConversationTurn, self.turn_id)
            turn.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=2)
            return self._create_customer(request)

        token = set_context(context)
        try:
            with self.assertRaises(HTTPException):
                wrap_tool_call(
                    self._request(),
                    expire_lease_during_execution,
                )
        finally:
            reset_context(token)
            context.db.close()

        self.assertIsNone(context.customer_id)
        with Session(self.engine) as db:
            self.assertEqual(len(db.scalars(select(Customer)).all()), 0)
            operation = db.scalar(select(ConversationToolOperation))
        self.assertEqual(operation.status, "pending")

    def test_failed_tool_rolls_back_mutation_but_persists_error_event(self):
        self._persist_call()
        result = self._execute(
            callback=lambda request: self._create_customer(request, succeeded=False)
        )
        self.assertEqual(result.status, "error")
        with Session(self.engine) as db:
            operation = db.scalar(select(ConversationToolOperation))
            events = db.scalars(
                select(ConversationMessage).order_by(ConversationMessage.sequence_no)
            ).all()
            self.assertEqual(operation.status, "failed")
            self.assertEqual(len(db.scalars(select(Customer)).all()), 0)
            self.assertEqual(operation.attempt_count, 1)
            self.assertEqual([row.event_type for row in events], ["tool_call", "tool_error"])
            self.assertEqual(decode_history(events)[-1].status, "error")

    def test_recovery_closes_unstarted_operation_without_executing_it(self):
        self._persist_call()
        recovered_claim = ConversationTurnClaim(
            turn_id=self.turn_id,
            session_id=self.session_id,
            business_id=1,
            fencing_token=2,
            attempt_count=2,
        )
        with Session(self.engine) as db:
            turn = db.get(ConversationTurn, self.turn_id)
            turn.fencing_token = 2
            db.commit()
        with Session(self.engine) as db:
            recover_pending_tool_operations(db, recovered_claim)

        with Session(self.engine) as db:
            operation = db.scalar(select(ConversationToolOperation))
            events = db.scalars(
                select(ConversationMessage).order_by(ConversationMessage.sequence_no)
            ).all()
            self.assertEqual(operation.status, "failed")
            self.assertEqual(operation.error_code, "not_committed_before_recovery")
            self.assertEqual([row.event_type for row in events], ["tool_call", "tool_error"])
            self.assertEqual(decode_history(events)[-1].status, "error")

    def test_recovery_closes_every_duplicate_call_linked_to_one_operation(self):
        calls = [self._call("provider-call-1"), self._call("provider-call-2")]
        with Session(self.engine) as db:
            persist_tool_call_batch(
                db,
                self.claim,
                AIMessage(content="", tool_calls=calls),
            )
            turn = db.get(ConversationTurn, self.turn_id)
            turn.fencing_token = 2
            db.commit()
        recovered_claim = ConversationTurnClaim(
            turn_id=self.turn_id,
            session_id=self.session_id,
            business_id=1,
            fencing_token=2,
            attempt_count=2,
        )
        with Session(self.engine) as db:
            recover_pending_tool_operations(db, recovered_claim)

        with Session(self.engine) as db:
            events = db.scalars(
                select(ConversationMessage).order_by(ConversationMessage.sequence_no)
            ).all()
        self.assertEqual(
            [row.event_type for row in events],
            ["tool_call", "tool_error", "tool_error"],
        )
        self.assertEqual(
            [message.tool_call_id for message in decode_history(events)[1:]],
            ["provider-call-1", "provider-call-2"],
        )

    def test_unknown_tool_and_nested_sensitive_arguments_are_omitted(self):
        calls = [
            {
                "id": "appointment-call",
                "name": "book_appointment",
                "args": {
                    "resource_id": 12,
                    "service_id": 34,
                    "special_notes": "Call me at +15551234567",
                    "metadata": {
                        "phone": "+15551234567",
                        "access_token": "must-not-persist",
                    },
                },
                "type": "tool_call",
            },
            {
                "id": "unknown-call",
                "name": "unregistered_sensitive_tool",
                "args": {
                    "phone": "+15551234567",
                    "api_token": "must-not-persist",
                },
                "type": "tool_call",
            },
        ]
        with Session(self.engine) as db:
            persist_tool_call_batch(
                db,
                self.claim,
                AIMessage(content="", tool_calls=calls),
            )
            event = db.scalar(
                select(ConversationMessage).where(
                    ConversationMessage.event_type == "tool_call"
                )
            )

        stored_calls = {call["id"]: call for call in event.tool_calls}
        self.assertEqual(
            stored_calls["appointment-call"]["args"],
            {"resource_id": 12, "service_id": 34},
        )
        self.assertEqual(stored_calls["unknown-call"]["args"], {})
        self.assertNotIn("+15551234567", json.dumps(event.tool_calls))
        self.assertNotIn("must-not-persist", json.dumps(event.tool_calls))

    def test_tool_error_response_and_event_do_not_expose_raw_details(self):
        self._persist_call()
        result = self._execute(
            callback=lambda request: ToolMessage(
                content=(
                    '{"success":false,"message":"phone +15551234567 '
                    'token secret-value"}'
                ),
                tool_call_id=request.tool_call["id"],
                name=request.tool_call["name"],
                status="error",
            )
        )
        self.assertNotIn("+15551234567", result.content)
        self.assertNotIn("secret-value", result.content)
        with Session(self.engine) as db:
            event = db.scalar(
                select(ConversationMessage).where(
                    ConversationMessage.event_type == "tool_error"
                )
            )
        self.assertNotIn("+15551234567", event.message)
        self.assertNotIn("secret-value", event.message)

    def test_uncertain_operation_reconciles_from_tenant_scoped_result_reference(self):
        self._persist_call()
        with Session(self.engine) as db:
            customer = Customer(
                business_id=1,
                name="Reconciled Customer",
                phone="+15550000000",
            )
            db.add(customer)
            db.flush()
            session = db.get(ConversationSession, self.session_id)
            session.customer_id = customer.id
            session.customer_verified_at = datetime.now(timezone.utc)
            session.verified_phone_hash = "c" * 64
            operation = db.scalar(select(ConversationToolOperation))
            operation.status = "uncertain"
            operation.result_entity_type = "customer"
            operation.result_entity_id = str(customer.id)
            turn = db.get(ConversationTurn, self.turn_id)
            turn.fencing_token = 2
            db.commit()

        recovered_claim = ConversationTurnClaim(
            turn_id=self.turn_id,
            session_id=self.session_id,
            business_id=1,
            fencing_token=2,
            attempt_count=2,
        )
        with Session(self.engine) as db:
            recover_pending_tool_operations(db, recovered_claim)

        with Session(self.engine) as db:
            operation = db.scalar(select(ConversationToolOperation))
            events = db.scalars(
                select(ConversationMessage).order_by(ConversationMessage.sequence_no)
            ).all()
        self.assertEqual(operation.status, "succeeded")
        self.assertEqual(operation.claim_fencing_token, 2)
        self.assertEqual(
            [row.event_type for row in events],
            ["tool_call", "tool_result"],
        )

    def test_uncertain_operation_without_authoritative_record_stays_blocked(self):
        self._persist_call()
        with Session(self.engine) as db:
            operation = db.scalar(select(ConversationToolOperation))
            operation.status = "uncertain"
            operation.result_entity_type = "customer"
            operation.result_entity_id = "987654321"
            turn = db.get(ConversationTurn, self.turn_id)
            turn.fencing_token = 2
            db.commit()

        recovered_claim = ConversationTurnClaim(
            turn_id=self.turn_id,
            session_id=self.session_id,
            business_id=1,
            fencing_token=2,
            attempt_count=2,
        )
        with Session(self.engine) as db:
            with self.assertRaises(HTTPException) as raised:
                recover_pending_tool_operations(db, recovered_claim)

        self.assertEqual(raised.exception.status_code, 409)
        with Session(self.engine) as db:
            operation = db.scalar(select(ConversationToolOperation))
            turn = db.get(ConversationTurn, self.turn_id)
            event_types = db.scalars(
                select(ConversationMessage.event_type).order_by(
                    ConversationMessage.sequence_no
                )
            ).all()
        self.assertEqual(operation.status, "uncertain")
        self.assertEqual(turn.failure_code, "execution_outcome_unknown")
        self.assertEqual(event_types, ["tool_call"])

    def test_uncertain_customer_reconciles_from_verified_session_link(self):
        self._persist_call()
        with Session(self.engine) as db:
            customer = Customer(
                business_id=1,
                name="Verified Customer",
                phone="+15550000000",
            )
            db.add(customer)
            db.flush()
            customer_id = customer.id
            session = db.get(ConversationSession, self.session_id)
            session.customer_id = customer_id
            session.customer_verified_at = datetime.now(timezone.utc)
            session.verified_phone_hash = "c" * 64
            operation = db.scalar(select(ConversationToolOperation))
            operation.status = "uncertain"
            turn = db.get(ConversationTurn, self.turn_id)
            turn.fencing_token = 2
            db.commit()

        recovered_claim = ConversationTurnClaim(
            turn_id=self.turn_id,
            session_id=self.session_id,
            business_id=1,
            fencing_token=2,
            attempt_count=2,
        )
        with Session(self.engine) as db:
            recover_pending_tool_operations(db, recovered_claim)

        with Session(self.engine) as db:
            operation = db.scalar(select(ConversationToolOperation))
        self.assertEqual(operation.status, "succeeded")
        self.assertEqual(operation.result_entity_type, "customer")
        self.assertEqual(operation.result_entity_id, str(customer_id))

    def test_tool_call_id_cannot_be_reused_with_different_arguments(self):
        self._persist_call()
        altered_call = self._call()
        altered_call["args"]["name"] = "Different Name"
        executions = []
        with self.assertRaises(HTTPException) as raised:
            self._execute(
                request=self._request(altered_call),
                callback=lambda request: executions.append(request),
            )
        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(executions, [])

    def test_completed_operation_is_not_repeated_under_a_new_tool_call_id(self):
        self._persist_call()
        execution_count = []
        self._execute(
            callback=lambda request: execution_count.append(request.tool_call["id"])
            or self._create_customer(request)
        )

        alias_call = self._call("provider-call-alias")
        with Session(self.engine) as db:
            persist_tool_call_batch(
                db,
                self.claim,
                AIMessage(content="", tool_calls=[alias_call]),
            )
        replay = self._execute(
            request=self._request(alias_call),
            callback=lambda request: execution_count.append(request.tool_call["id"])
            or self._create_customer(request),
        )

        self.assertEqual(replay.status, "success")
        self.assertEqual(execution_count, ["provider-call-1"])
        with Session(self.engine) as db:
            operations = db.scalars(select(ConversationToolOperation)).all()
            events = db.scalars(
                select(ConversationMessage).order_by(ConversationMessage.sequence_no)
            ).all()
        self.assertEqual(len(operations), 1)
        self.assertEqual(
            [row.event_type for row in events],
            ["tool_call", "tool_result", "tool_call", "tool_result"],
        )
        self.assertEqual(
            [message.tool_call_id for message in decode_history(events)[1::2]],
            ["provider-call-1", "provider-call-alias"],
        )

    def test_tool_result_events_follow_call_order_for_a_batch(self):
        calls = [self._call("provider-call-1"), self._call("provider-call-2")]
        with Session(self.engine) as db:
            persist_tool_call_batch(
                db,
                self.claim,
                AIMessage(content="", tool_calls=calls),
            )

        for call in calls:
            result = self._execute(
                request=self._request(call),
                callback=lambda request: ToolMessage(
                    content='{"success":true}',
                    tool_call_id=request.tool_call["id"],
                    name=request.tool_call["name"],
                ),
            )
            self.assertEqual(result.status, "success")

        with Session(self.engine) as db:
            events = db.scalars(
                select(ConversationMessage).order_by(ConversationMessage.sequence_no)
            ).all()
        self.assertEqual(
            [row.event_type for row in events],
            ["tool_call", "tool_result", "tool_result"],
        )
        self.assertEqual(
            [message.tool_call_id for message in decode_history(events)[1:]],
            ["provider-call-1", "provider-call-2"],
        )

    def _close_ticket_context(self, db, *, customer_id):
        customer = Customer(
            id=customer_id,
            business_id=1,
            name="Ticket Owner",
            phone="+15550000000",
        )
        db.add(customer)
        db.flush()
        session = db.get(ConversationSession, self.session_id)
        session.customer_id = customer_id
        session.customer_verified_at = datetime.now(timezone.utc)
        session.verified_phone_hash = "v" * 64
        session.expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
        ticket = Ticket(
            business_id=1,
            customer_id=customer_id,
            subject="Open issue",
            description="Needs attention",
            status="OPEN",
            priority="MEDIUM",
        )
        db.add(ticket)
        db.flush()
        db.commit()
        context = AgentContext(
            db=Session(self.engine),
            business_id=1,
            channel="web",
            customer_id=customer_id,
            customer_verified=True,
            verified_phone_hash="v" * 64,
            session_id=self.session_id,
            turn_claim=self.claim,
            operation_session_factory=self.session_factory,
        )
        return context, ticket.id

    def _execute_close_ticket_tool(self, request):
        result = close_ticket.invoke(
            {"ticket_id": request.tool_call["args"]["ticket_id"]}
        )
        return ToolMessage(
            content=json.dumps(result),
            tool_call_id=request.tool_call["id"],
            name=request.tool_call["name"],
            status="success" if result.get("success") else "error",
        )

    def test_close_ticket_executes_and_replays_through_operation_ledger(self):
        with Session(self.engine) as db:
            context, ticket_id = self._close_ticket_context(db, customer_id=10)
        call = {
            "id": "close-call-1",
            "name": "close_ticket",
            "args": {"ticket_id": ticket_id},
            "type": "tool_call",
        }
        with Session(self.engine) as db:
            persist_tool_call_batch(
                db,
                self.claim,
                AIMessage(content="", tool_calls=[call]),
            )

        token = set_context(context)
        try:
            result = wrap_tool_call(
                self._request(call),
                self._execute_close_ticket_tool,
            )
            self.assertEqual(result.status, "success")
            replay_attempts = []

            def unexpected_execute(request):
                replay_attempts.append(request)
                raise AssertionError("Replay must not re-execute the tool.")

            replay = wrap_tool_call(
                self._request(call),
                unexpected_execute,
            )
        finally:
            reset_context(token)
            context.db.close()

        self.assertEqual(replay.status, "success")
        self.assertEqual(replay_attempts, [])
        with Session(self.engine) as db:
            self.assertEqual(db.get(Ticket, ticket_id).status, "CLOSED")
            operation = db.scalar(select(ConversationToolOperation))
            self.assertEqual(operation.status, "succeeded")
            self.assertEqual(operation.result_entity_type, "ticket")
            self.assertEqual(operation.result_entity_id, str(ticket_id))
            self.assertEqual(
                operation.result_snapshot["data"]["status"], "CLOSED"
            )
            events = db.scalars(
                select(ConversationMessage)
                .where(ConversationMessage.event_type == "tool_result")
                .order_by(ConversationMessage.sequence_no)
            ).all()
            self.assertEqual(len(events), 1)

    def test_close_ticket_rejects_other_customers_ticket_through_ledger(self):
        with Session(self.engine) as db:
            context, other_ticket_id = self._close_ticket_context(
                db, customer_id=10
            )
            intruder = Customer(
                business_id=1,
                name="Other Customer",
                phone="+15559999999",
            )
            db.add(intruder)
            db.flush()
            foreign_ticket = Ticket(
                business_id=1,
                customer_id=intruder.id,
                subject="Not yours",
                description="Other customer ticket",
                status="OPEN",
                priority="LOW",
            )
            db.add(foreign_ticket)
            db.commit()
            foreign_ticket_id = foreign_ticket.id
        call = {
            "id": "close-call-2",
            "name": "close_ticket",
            "args": {"ticket_id": foreign_ticket_id},
            "type": "tool_call",
        }
        with Session(self.engine) as db:
            persist_tool_call_batch(
                db,
                self.claim,
                AIMessage(content="", tool_calls=[call]),
            )

        token = set_context(context)
        try:
            result = wrap_tool_call(
                self._request(call),
                self._execute_close_ticket_tool,
            )
        finally:
            reset_context(token)
            context.db.close()

        self.assertEqual(result.status, "error")
        with Session(self.engine) as db:
            self.assertEqual(db.get(Ticket, foreign_ticket_id).status, "OPEN")
            self.assertEqual(db.get(Ticket, other_ticket_id).status, "OPEN")
            operation = db.scalar(select(ConversationToolOperation))
            self.assertEqual(operation.status, "failed")

    def _tool_call_events(self, db):
        return db.scalars(
            select(ConversationMessage)
            .where(ConversationMessage.event_type == "tool_call")
            .order_by(ConversationMessage.sequence_no)
        ).all()

    def _persist_ai_message(self, message):
        with Session(self.engine) as db:
            persist_tool_call_batch(db, self.claim, message)

    def test_tool_call_event_preserves_string_assistant_text(self):
        self._persist_ai_message(
            AIMessage(
                content="Let me check available slots for you.",
                tool_calls=[self._call()],
            )
        )
        with Session(self.engine) as db:
            events = self._tool_call_events(db)
            self.assertEqual(len(events), 1)
            self.assertEqual(
                events[0].message, "Let me check available slots for you."
            )
            self.assertEqual(events[0].sender, "assistant")

    def test_tool_call_event_preserves_text_with_multiple_calls(self):
        calls = [self._call("call-a"), self._call("call-b")]
        self._persist_ai_message(
            AIMessage(content="Checking two things.", tool_calls=calls)
        )
        with Session(self.engine) as db:
            events = self._tool_call_events(db)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].message, "Checking two things.")
            self.assertEqual(len(events[0].tool_calls), 2)

    def test_tool_call_event_without_text_stays_empty(self):
        self._persist_ai_message(AIMessage(content="", tool_calls=[self._call()]))
        with Session(self.engine) as db:
            events = self._tool_call_events(db)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].message, "")

    def test_structured_content_keeps_only_text_blocks(self):
        self._persist_ai_message(
            AIMessage(
                content=[
                    {"type": "text", "text": "Here are your options. "},
                    {"type": "reasoning", "text": "hidden chain-of-thought"},
                    {"type": "output_text", "text": "Done."},
                    {"type": "tool_use", "id": "x"},
                    "malformed-block",
                    {"type": "text"},
                    {"type": "text", "text": 123},
                ],
                tool_calls=[self._call()],
            )
        )
        with Session(self.engine) as db:
            events = self._tool_call_events(db)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].message, "Here are your options. Done.")
            self.assertNotIn("hidden", events[0].message)
            self.assertNotIn("reasoning", json.dumps(events[0].event_data or {}))

    def test_persisted_tool_call_text_round_trips_through_codec(self):
        call = self._call()
        self._persist_ai_message(
            AIMessage(content="Checking now.", tool_calls=[call])
        )
        result = self._execute(request=self._request(call))
        self.assertEqual(result.status, "success")
        with Session(self.engine) as db:
            events = db.scalars(
                select(ConversationMessage).order_by(
                    ConversationMessage.sequence_no
                )
            ).all()
            messages = decode_history(events)
        self.assertEqual(len(messages), 2)
        self.assertIsInstance(messages[0], AIMessage)
        self.assertEqual(messages[0].content, "Checking now.")
        self.assertEqual(messages[0].tool_calls[0]["id"], call["id"])
        self.assertEqual(messages[1].tool_call_id, call["id"])

        reencoded = encode_messages(messages, turn_id=self.turn_id)
        self.assertEqual(reencoded[0]["event_type"], "tool_call")
        self.assertEqual(reencoded[0]["message"], "Checking now.")
        self.assertEqual(reencoded[1]["event_type"], "tool_result")

    def test_legacy_empty_tool_call_events_still_decode(self):
        self._persist_call()
        result = self._execute()
        self.assertEqual(result.status, "success")
        with Session(self.engine) as db:
            events = db.scalars(
                select(ConversationMessage).order_by(
                    ConversationMessage.sequence_no
                )
            ).all()
            messages = decode_history(events)
        self.assertEqual(messages[0].content, "")
        self.assertTrue(messages[0].tool_calls)

    def test_retry_with_same_call_ids_does_not_duplicate_event_or_text(self):
        message = AIMessage(
            content="Same text.", tool_calls=[self._call()]
        )
        self._persist_ai_message(message)
        self._persist_ai_message(message)
        with Session(self.engine) as db:
            events = self._tool_call_events(db)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].message, "Same text.")

    def test_retry_with_new_call_ids_appends_separate_event_with_own_text(self):
        self._persist_ai_message(
            AIMessage(content="First attempt.", tool_calls=[self._call("call-1")])
        )
        self._persist_ai_message(
            AIMessage(content="Second attempt.", tool_calls=[self._call("call-2")])
        )
        with Session(self.engine) as db:
            events = self._tool_call_events(db)
            self.assertEqual(len(events), 2)
            self.assertEqual(
                [event.message for event in events],
                ["First attempt.", "Second attempt."],
            )

    def _execute_named_tool(self, name, args, output):
        call = {
            "id": f"call-{name}",
            "name": name,
            "args": args,
            "type": "tool_call",
        }
        with Session(self.engine) as db:
            persist_tool_call_batch(
                db, self.claim, AIMessage(content="", tool_calls=[call])
            )

        def callback(request):
            return ToolMessage(
                content=json.dumps(output),
                tool_call_id=request.tool_call["id"],
                name=name,
                status="success" if output.get("success") else "error",
            )

        return self._execute(request=self._request(call), callback=callback)

    def _result_events(self, db):
        return db.scalars(
            select(ConversationMessage)
            .where(ConversationMessage.event_type.in_(
                ["tool_result", "tool_error"]
            ))
            .order_by(ConversationMessage.sequence_no)
        ).all()

    def test_tool_result_event_contains_allowlisted_slot_projection(self):
        result = self._execute_named_tool(
            "find_available_slots",
            {
                "resource_id": 1,
                "service_id": 2,
                "appointment_date": "2030-01-15",
            },
            {
                "success": True,
                "message": "Available slots found.",
                "data": {
                    "resource_id": 1,
                    "service_id": 2,
                    "appointment_date": "2030-01-15",
                    "weekday": "Wednesday",
                    "available": True,
                    "slots": ["10:00", "11:00"],
                    "internal_debug": "MUST_NOT_PERSIST",
                },
            },
        )
        self.assertEqual(result.status, "success")
        with Session(self.engine) as db:
            events = self._result_events(db)
            self.assertEqual(len(events), 1)
            payload = json.loads(events[0].message)
        self.assertEqual(payload["success"], True)
        self.assertEqual(payload["message"], "Available slots found.")
        self.assertEqual(payload["data"]["slots"], ["10:00", "11:00"])
        self.assertEqual(payload["data"]["weekday"], "Wednesday")
        self.assertNotIn("internal_debug", events[0].message)
        self.assertNotIn("MUST_NOT_PERSIST", events[0].message)

    def test_tool_result_event_excludes_appointment_pii_and_notes(self):
        result = self._execute_named_tool(
            "cancel_my_appointment",
            {"appointment_id": 5},
            {
                "success": True,
                "message": "Appointment cancelled successfully.",
                "data": {
                    "appointment_id": 5,
                    "business_id": 1,
                    "customer_id": 10,
                    "resource_id": 1,
                    "appointment_date": "2030-01-15",
                    "start_time": "10:00:00",
                    "end_time": "10:30:00",
                    "status": "BOOKED",
                    "special_notes": "Secret note",
                    "customer_phone": "+15551234567",
                },
            },
        )
        self.assertEqual(result.status, "success")
        with Session(self.engine) as db:
            events = self._result_events(db)
            self.assertEqual(len(events), 1)
            payload = json.loads(events[0].message)
        data = payload["data"]
        self.assertEqual(data["appointment_id"], 5)
        self.assertEqual(data["status"], "BOOKED")
        self.assertEqual(data["start_time"], "10:00:00")
        for forbidden in (
            "special_notes",
            "Secret note",
            "customer_phone",
            "+15551234567",
            "business_id",
            "customer_id",
        ):
            self.assertNotIn(forbidden, events[0].message)

    def test_tool_error_event_uses_only_safe_failure_content(self):
        result = self._execute_named_tool(
            "find_available_slots",
            {"resource_id": 1, "service_id": 2, "appointment_date": "2030-01-15"},
            {
                "success": False,
                "message": "leaked +15551234567 token secret-value",
                "data": {"preferred_time": "25:99"},
            },
        )
        self.assertEqual(result.status, "error")
        with Session(self.engine) as db:
            events = self._result_events(db)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].event_type, "tool_error")
            payload = json.loads(events[0].message)
        self.assertEqual(payload["success"], False)
        self.assertEqual(payload["message"], "Tool operation failed.")
        self.assertEqual(payload["error_code"], "tool_execution_failed")
        self.assertNotIn("+15551234567", events[0].message)
        self.assertNotIn("secret-value", events[0].message)
        self.assertNotIn("preferred_time", events[0].message)

    def test_read_only_tool_result_survives_decode_and_reencode(self):
        self._execute_named_tool(
            "find_available_days",
            {
                "resource_id": 1,
                "service_id": 2,
                "date_request": "next week",
            },
            {
                "success": True,
                "message": "Found 2 available date(s).",
                "data": {
                    "resource_id": 1,
                    "service_id": 2,
                    "start_date": "2030-01-13",
                    "end_date": "2030-01-19",
                    "preferred_time": None,
                    "available_days": ["2030-01-15", "2030-01-16"],
                    "internal": "drop-me",
                },
            },
        )
        with Session(self.engine) as db:
            events = db.scalars(
                select(ConversationMessage).order_by(
                    ConversationMessage.sequence_no
                )
            ).all()
            messages = decode_history(events)
        self.assertEqual(len(messages), 2)
        tool_message = messages[1]
        self.assertEqual(tool_message.name, "find_available_days")
        content = json.loads(tool_message.content)
        self.assertEqual(
            content["data"]["available_days"], ["2030-01-15", "2030-01-16"]
        )
        self.assertNotIn("drop-me", tool_message.content)
        reencoded = encode_messages(messages, turn_id=self.turn_id)
        self.assertEqual(reencoded[1]["event_type"], "tool_result")
        self.assertEqual(reencoded[1]["message"], tool_message.content)

    def test_recovery_result_event_uses_safe_projection_shape(self):
        call = self._call()
        with Session(self.engine) as db:
            persist_tool_call_batch(
                db, self.claim, AIMessage(content="", tool_calls=[call])
            )
            customer = Customer(
                business_id=1,
                name="Recovered",
                phone="+15550000000",
            )
            db.add(customer)
            db.flush()
            session = db.get(ConversationSession, self.session_id)
            session.customer_id = customer.id
            session.customer_verified_at = datetime.now(timezone.utc)
            session.verified_phone_hash = "c" * 64
            operation = db.scalar(select(ConversationToolOperation))
            operation.status = "uncertain"
            operation.result_entity_type = "customer"
            operation.result_entity_id = str(customer.id)
            turn = db.get(ConversationTurn, self.turn_id)
            turn.fencing_token = 2
            db.commit()

        recovered_claim = ConversationTurnClaim(
            turn_id=self.turn_id,
            session_id=self.session_id,
            business_id=1,
            fencing_token=2,
            attempt_count=2,
        )
        with Session(self.engine) as db:
            recover_pending_tool_operations(db, recovered_claim)
            events = self._result_events(db)
        self.assertEqual(len(events), 1)
        payload = json.loads(events[0].message)
        self.assertEqual(payload["success"], True)
        self.assertNotIn("phone", events[0].message)
        self.assertNotIn("+15550000000", events[0].message)

    def test_knowledge_projection_limits_results_and_truncates_content(self):
        result = self._execute_named_tool(
            "search_business_knowledge",
            {"query": "hours"},
            {
                "success": True,
                "message": "Found 12 relevant knowledge item(s).",
                "data": {
                    "results": [
                        {
                            "knowledge_id": index,
                            "category": "hours",
                            "title": f"Item {index}",
                            "content": "x" * 600,
                            "internal_note": "drop-me",
                        }
                        for index in range(12)
                    ]
                },
            },
        )
        self.assertEqual(result.status, "success")
        with Session(self.engine) as db:
            events = self._result_events(db)
            self.assertEqual(len(events), 1)
            payload = json.loads(events[0].message)
        results = payload["data"]["results"]
        self.assertEqual(len(results), 10)
        self.assertEqual(results[0]["knowledge_id"], 0)
        self.assertEqual(results[-1]["knowledge_id"], 9)
        for entry in results:
            self.assertEqual(len(entry["content"]), 500)
            self.assertNotIn("internal_note", entry)
        self.assertNotIn("drop-me", events[0].message)

    def test_book_projection_includes_service_id_from_canonical_args(self):
        output = {
            "success": True,
            "message": "Appointment booked successfully.",
            "data": {
                "appointment_id": 5,
                "business_id": 1,
                "customer_id": 10,
                "resource_id": 1,
                "appointment_date": "2030-01-15",
                "start_time": "10:00:00",
                "end_time": "10:30:00",
                "status": "BOOKED",
                "special_notes": "Secret note",
            },
        }
        with_args = json.loads(
            _history_tool_content(
                "book_appointment",
                output,
                succeeded=True,
                canonical_args={"service_id": 30},
            )
        )
        self.assertEqual(with_args["data"]["service_id"], 30)
        self.assertEqual(with_args["data"]["appointment_id"], 5)
        for forbidden in (
            "business_id",
            "customer_id",
            "special_notes",
            "Secret note",
        ):
            self.assertNotIn(forbidden, json.dumps(with_args))

        without_args = json.loads(
            _history_tool_content(
                "book_appointment", output, succeeded=True
            )
        )
        self.assertNotIn("service_id", without_args["data"])

    def test_replay_uses_persisted_history_projection_for_new_events(self):
        with Session(self.engine) as db:
            context, ticket_id = self._close_ticket_context(db, customer_id=10)
        call = {
            "id": "close-replay-2",
            "name": "close_ticket",
            "args": {"ticket_id": ticket_id},
            "type": "tool_call",
        }
        with Session(self.engine) as db:
            persist_tool_call_batch(
                db, self.claim, AIMessage(content="", tool_calls=[call])
            )
        token = set_context(context)
        try:
            wrap_tool_call(self._request(call), self._execute_close_ticket_tool)
            with Session(self.engine) as db:
                event = db.scalar(
                    select(ConversationMessage).where(
                        ConversationMessage.event_type == "tool_result"
                    )
                )
                persisted_content = event.message
            replay = wrap_tool_call(
                self._request(call),
                lambda request: self.fail(
                    "Replay must not re-execute the tool."
                ),
            )
        finally:
            reset_context(token)
            context.db.close()
        self.assertEqual(replay.content, persisted_content)
        self.assertIn('"subject"', replay.content)
        self.assertNotIn("customer_id", replay.content)

    def test_legacy_stub_event_falls_back_to_result_snapshot(self):
        with Session(self.engine) as db:
            context, ticket_id = self._close_ticket_context(db, customer_id=10)
        call = {
            "id": "close-replay-3",
            "name": "close_ticket",
            "args": {"ticket_id": ticket_id},
            "type": "tool_call",
        }
        with Session(self.engine) as db:
            persist_tool_call_batch(
                db, self.claim, AIMessage(content="", tool_calls=[call])
            )
        token = set_context(context)
        try:
            wrap_tool_call(self._request(call), self._execute_close_ticket_tool)
            with Session(self.engine) as db:
                event = db.scalar(
                    select(ConversationMessage).where(
                        ConversationMessage.event_type == "tool_result"
                    )
                )
                event.message = _safe_tool_content(
                    succeeded=True, error_code=None
                )
                operation = db.scalar(select(ConversationToolOperation))
                snapshot_json = _canonical_json(operation.result_snapshot)
                db.commit()
            replay = wrap_tool_call(
                self._request(call),
                lambda request: self.fail(
                    "Replay must not re-execute the tool."
                ),
            )
        finally:
            reset_context(token)
            context.db.close()
        self.assertEqual(replay.content, snapshot_json)
        self.assertIn('"status":"CLOSED"', replay.content)


if __name__ == "__main__":
    unittest.main()
