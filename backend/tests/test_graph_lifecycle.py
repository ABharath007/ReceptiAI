import os
import subprocess
import sys
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from fastapi import HTTPException
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker

import app.ai.graph as graph_module
from app.ai.context import AgentContext
from app.ai.context_manager import reset_context, set_context
from app.ai.state import ReceptionState
from app.database.base import Base
from app.models.appointment import Appointment
from app.models.appointment_service import AppointmentService
from app.models.appointment_status_history import AppointmentStatusHistory
from app.models.business import Business
from app.models.conversation_message import ConversationMessage
from app.models.conversation_session import ConversationSession
from app.models.conversation_tool_operation import ConversationToolOperation
from app.models.conversation_turn import ConversationTurn
from app.models.customer import Customer
from app.models.customer_memory import CustomerMemory
from app.models.resource import Resource
from app.models.resource_service import ResourceService
from app.models.service import Service
from app.models.ticket import Ticket
from app.services.conversation_orchestrator import orchestrate_conversation
from app.services.conversation_turn_service import (
    ConversationTurnClaim,
    claim_conversation_turn,
)


NOW = datetime.now(timezone.utc)
BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class FakeLLM:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def invoke(self, _messages):
        index = min(self.calls, len(self.responses) - 1)
        self.calls += 1
        response = self.responses[index]
        if callable(response):
            response = response()
        if isinstance(response, Exception):
            raise response
        return response


def _tool_call(call_id, name="find_service_by_name", args=None):
    return {
        "id": call_id,
        "name": name,
        "args": args if args is not None else {"service_name": "Missing"},
        "type": "tool_call",
    }


class GraphLifecycleTests(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.engine = create_engine(
            f"sqlite+pysqlite:///{self.db_path}",
            connect_args={"check_same_thread": False, "timeout": 30},
        )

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
                    slug="graph-lifecycle",
                    name="Graph Lifecycle",
                    industry="Testing",
                    phone="111",
                    email="graph@example.test",
                )
            )
            db.add(
                Service(
                    id=41,
                    business_id=1,
                    name="Consultation",
                    duration_minutes=30,
                    price=100,
                )
            )
            db.commit()
        self._llm_patcher = None

    def tearDown(self):
        if self._llm_patcher is not None:
            self._llm_patcher.stop()
        graph_module._llm_with_tools = None
        self.engine.dispose()
        os.remove(self.db_path)

    def _use_llm(self, responses):
        fake = FakeLLM(responses)
        self._llm_patcher = patch.object(
            graph_module,
            "_get_llm_with_tools",
            return_value=fake,
        )
        self._llm_patcher.start()
        return fake

    def _session_row(self, db):
        session = ConversationSession(
            business_id=1,
            channel="website",
            status="active",
            started_at=NOW,
            last_activity_at=NOW,
            expires_at=NOW + timedelta(hours=1),
        )
        db.add(session)
        db.commit()
        db.refresh(session)
        return session

    def _turn_rows(self, db, session_id):
        turn = ConversationTurn(
            id=str(uuid.uuid4()),
            business_id=1,
            session_id=session_id,
            idempotency_key_hash="a" * 64,
            request_hash="b" * 64,
            status="running",
            lease_expires_at=NOW + timedelta(minutes=5),
            attempt_count=1,
            fencing_token=1,
            failure_code="execution_started",
        )
        db.add(turn)
        db.commit()
        return turn

    def _state(self, session_id=None):
        return {
            "messages": [HumanMessage(content="Hello")],
            "business_id": 1,
            "customer_id": None,
            "customer_phone": None,
            "intent": None,
            "resource_id": None,
            "service_id": None,
            "appointment_date": None,
            "available_slots": None,
            "ticket_id": None,
            "session_id": session_id,
            "response": None,
            "tool_cycle_count": 0,
        }

    def _context(self, db, *, claim=None, session_factory=None):
        return AgentContext(
            db=db,
            business_id=1,
            session_id=1,
            turn_claim=claim,
            operation_session_factory=session_factory,
        )

    def _invoke_with_context(self, context, state):
        token = set_context(context)
        try:
            return graph_module.reception_graph.invoke(
                state, config={"max_concurrency": 1}
            )
        finally:
            reset_context(token)

    # -------------------------------------------------------------
    # D1: infrastructure exceptions propagate; usage errors do not
    # -------------------------------------------------------------

    def test_infrastructure_http_exception_propagates_through_tool_node(self):
        with self.session_factory() as db:
            session = self._session_row(db)
            turn = self._turn_rows(db, session.id)
            claim = ConversationTurnClaim(
                turn_id=turn.id,
                session_id=session.id,
                business_id=1,
                fencing_token=1,
                attempt_count=1,
            )

            def broken_factory():
                raise HTTPException(
                    status_code=503, detail="operation store unavailable"
                )

            db.commit()
            context = self._context(
                db,
                claim=claim,
                session_factory=broken_factory,
            )
            self._use_llm(
                [
                    AIMessage(
                        content="",
                        tool_calls=[
                            _tool_call("call-1", args={"service_name": "Consultation"})
                        ],
                    ),
                    AIMessage(content="unreachable"),
                ]
            )
            with self.assertRaises(HTTPException) as raised:
                self._invoke_with_context(context, self._state(session.id))

        self.assertEqual(raised.exception.status_code, 503)

    def test_fencing_violation_propagates_instead_of_tool_message(self):
        with self.session_factory() as db:
            session = self._session_row(db)
            turn = self._turn_rows(db, session.id)
            claim = ConversationTurnClaim(
                turn_id=turn.id,
                session_id=session.id,
                business_id=1,
                fencing_token=1,
                attempt_count=1,
            )
            # Stale the fencing token after the claim was issued.
            turn.fencing_token = 2
            db.commit()

            context = self._context(
                db,
                claim=claim,
                session_factory=self.session_factory,
            )
            self._use_llm(
                [
                    AIMessage(
                        content="",
                        tool_calls=[
                            _tool_call("call-1", args={"service_name": "Consultation"})
                        ],
                    )
                ]
            )
            with self.assertRaises(HTTPException):
                self._invoke_with_context(context, self._state(session.id))

    def test_tool_usage_error_still_becomes_error_tool_message(self):
        with self.session_factory() as db:
            context = self._context(db)
            self._use_llm(
                [
                    AIMessage(
                        content="",
                        tool_calls=[_tool_call("call-1", args={})],
                    ),
                    AIMessage(content="Recovered response."),
                ]
            )
            result = self._invoke_with_context(context, self._state())

        messages = result["messages"]
        tool_messages = [m for m in messages if isinstance(m, ToolMessage)]
        self.assertTrue(tool_messages)
        self.assertTrue(
            any(m.status == "error" for m in tool_messages),
            "expected at least one error ToolMessage",
        )
        self.assertEqual(messages[-1].content, "Recovered response.")

    def test_orchestrator_fails_durable_turn_on_graph_exception(self):
        with self.session_factory() as db:
            session = self._session_row(db)
            claim = claim_conversation_turn(
                db,
                business_id=1,
                session_id=session.id,
                channel="website",
                message="Hello",
                idempotency_key="graph-lifecycle-key",
                now=NOW,
            )
            self._use_llm(
                [HTTPException(status_code=503, detail="provider down")]
            )
            with self.assertRaises(HTTPException):
                orchestrate_conversation(
                    db,
                    business_id=1,
                    channel="website",
                    session=session,
                    message="Hello",
                    turn_claim=claim,
                )
            turn = db.get(ConversationTurn, claim.turn_id)

        self.assertEqual(turn.status, "failed")
        self.assertEqual(turn.failure_code, "execution_outcome_unknown")

    # -------------------------------------------------------------
    # D2: bounded tool-execution cycles
    # -------------------------------------------------------------

    def test_cycle_limit_raises_controlled_error(self):
        with self.session_factory() as db:
            context = self._context(db)
            counter = {"n": 0}

            def looping_call():
                counter["n"] += 1
                return AIMessage(
                    content="",
                    tool_calls=[
                        _tool_call(
                            f"call-{counter['n']}",
                            args={"service_name": "Missing"},
                        )
                    ],
                )

            fake = self._use_llm([looping_call])
            with patch.object(graph_module, "MAX_TOOL_CYCLES", 3):
                with self.assertRaises(graph_module.ToolCycleLimitExceeded):
                    self._invoke_with_context(context, self._state())

        # One initial response plus one per allowed cycle, then the
        # cycle that exceeds the limit raises before routing to tools.
        self.assertEqual(fake.calls, 4)

    def test_multiple_calls_in_one_tool_node_pass_count_as_one_cycle(self):
        with self.session_factory() as db:
            context = self._context(db)
            self._use_llm(
                [
                    AIMessage(
                        content="",
                        tool_calls=[
                            _tool_call("call-1", args={"service_name": "Missing"}),
                            _tool_call("call-2", args={"service_name": "Missing"}),
                        ],
                    ),
                    AIMessage(content="Done."),
                ]
            )
            result = self._invoke_with_context(context, self._state())

        messages = result["messages"]
        tool_messages = [m for m in messages if isinstance(m, ToolMessage)]
        self.assertEqual(len(tool_messages), 2)
        self.assertEqual(result["tool_cycle_count"], 1)
        self.assertEqual(messages[-1].content, "Done.")

    def test_below_limit_multi_cycle_completes(self):
        with self.session_factory() as db:
            context = self._context(db)
            self._use_llm(
                [
                    AIMessage(
                        content="",
                        tool_calls=[
                            _tool_call("call-1", args={"service_name": "Consultation"})
                        ],
                    ),
                    AIMessage(
                        content="",
                        tool_calls=[
                            _tool_call("call-2", args={"service_name": "Consultation"})
                        ],
                    ),
                    AIMessage(content="All set."),
                ]
            )
            result = self._invoke_with_context(context, self._state())

        self.assertEqual(result["tool_cycle_count"], 2)
        self.assertEqual(result["messages"][-1].content, "All set.")

    # -------------------------------------------------------------
    # D3: explicit transaction ownership
    # -------------------------------------------------------------

    def test_chatbot_does_not_commit_pending_session_work(self):
        db = Session(self.engine)
        try:
            pending = Customer(
                business_id=1,
                name="Uncommitted",
                phone="999",
            )
            db.add(pending)
            db.flush()
            context = self._context(db)
            self._use_llm([AIMessage(content="Hello back.")])
            self._invoke_with_context(context, self._state())

            # The chatbot node must not commit unrelated pending work:
            # the request transaction is still open and a rollback
            # discards the pending row.
            self.assertTrue(db.in_transaction())
            db.rollback()
            with self.session_factory() as check:
                visible = check.scalar(
                    select(Customer).where(Customer.phone == "999")
                )
            self.assertIsNone(visible)
        finally:
            db.rollback()
            db.close()

    def test_durable_tool_operation_atomicity_unchanged(self):
        with self.session_factory() as db:
            session = self._session_row(db)
            turn = self._turn_rows(db, session.id)
            claim = ConversationTurnClaim(
                turn_id=turn.id,
                session_id=session.id,
                business_id=1,
                fencing_token=1,
                attempt_count=1,
            )
            context = self._context(
                db, claim=claim, session_factory=self.session_factory
            )
            self._use_llm(
                [
                    AIMessage(
                        content="",
                        tool_calls=[
                            _tool_call("call-1", args={"service_name": "Consultation"})
                        ],
                    ),
                    AIMessage(content="Booked lookup done."),
                ]
            )
            result = self._invoke_with_context(context, self._state(session.id))

            operation = db.scalar(select(ConversationToolOperation))
            events = db.scalars(
                select(ConversationMessage).where(
                    ConversationMessage.turn_id == turn.id
                )
            ).all()

        self.assertEqual(result["messages"][-1].content, "Booked lookup done.")
        self.assertIsNotNone(operation)
        self.assertEqual(operation.status, "succeeded")
        self.assertTrue(
            any(e.event_type == "tool_call" for e in events)
        )
        self.assertTrue(
            any(e.event_type == "tool_result" for e in events)
        )

    # -------------------------------------------------------------
    # D4: lazy LLM initialization
    # -------------------------------------------------------------

    def test_import_does_not_initialize_llm(self):
        script = (
            "import app.ai.graph as g;"
            "assert g._llm_with_tools is None;"
            "assert not hasattr(g, 'llm_with_tools');"
            "print('lazy-import-ok')"
        )
        env = dict(os.environ)
        env.pop("GROQ_API_KEY", None)
        completed = subprocess.run(
            [sys.executable, "-c", script],
            cwd=BACKEND_DIR,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("lazy-import-ok", completed.stdout)

    def test_llm_initialized_once_and_reused(self):
        instances = []

        class FakeChatGroq:
            def __init__(self, **kwargs):
                instances.append(kwargs)

            def bind_tools(self, tools):
                return ("bound", tuple(tools))

        graph_module._llm_with_tools = None
        with patch.object(graph_module, "ChatGroq", FakeChatGroq):
            first = graph_module._get_llm_with_tools()
            second = graph_module._get_llm_with_tools()

        self.assertIs(first, second)
        self.assertEqual(len(instances), 1)
        self.assertEqual(instances[0]["model"], "openai/gpt-oss-120b")
        self.assertEqual(instances[0]["temperature"], 0)
        self.assertEqual(first[0], "bound")

    def test_missing_credentials_fail_at_execution_time(self):
        graph_module._llm_with_tools = None
        with patch.object(
            graph_module,
            "ChatGroq",
            side_effect=ValueError("GROQ_API_KEY is required"),
        ):
            with self.assertRaises(ValueError):
                graph_module._get_llm_with_tools()
        self.assertIsNone(graph_module._llm_with_tools)


if __name__ == "__main__":
    unittest.main()
