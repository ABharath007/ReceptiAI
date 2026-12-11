import importlib
from datetime import datetime, timedelta, timezone
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
    message_to_dict,
)
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session

from app.ai.history_codec import (
    HistoryCodecError,
    decode_history,
    encode_messages,
)
from app.database.base import Base
from app.models.business import Business
from app.models.conversation_message import ConversationMessage
from app.models.conversation_session import ConversationSession
from app.models.conversation_tool_operation import ConversationToolOperation
from app.models.conversation_turn import ConversationTurn
from app.models.customer import Customer


NOW = datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)


def stored_event(
    event_id,
    *,
    sequence_no,
    sender,
    message,
    event_type="legacy_message",
    created_at=NOW,
    tool_calls=None,
    event_data=None,
    tool_call_id=None,
    tool_name=None,
    turn_id=None,
):
    return SimpleNamespace(
        id=event_id,
        sequence_no=sequence_no,
        sender=sender,
        message=message,
        event_type=event_type,
        created_at=created_at,
        tool_calls=tool_calls,
        event_data=event_data,
        tool_call_id=tool_call_id,
        tool_name=tool_name,
        turn_id=turn_id,
    )


class ConversationHistoryCodecTests(unittest.TestCase):
    def test_legacy_user_assistant_and_unknown_senders_are_preserved(self):
        messages = decode_history(
            [
                stored_event(1, sequence_no=1, sender="user", message="Question"),
                stored_event(2, sequence_no=2, sender="assistant", message="Answer"),
                stored_event(3, sequence_no=3, sender="system", message="Legacy text"),
                stored_event(
                    4,
                    sequence_no=4,
                    sender="imported-agent",
                    message="Imported text",
                ),
            ]
        )

        self.assertIsInstance(messages[0], HumanMessage)
        self.assertEqual(messages[0].content, "Question")
        self.assertIsInstance(messages[1], AIMessage)
        self.assertEqual(messages[1].content, "Answer")
        self.assertIsInstance(messages[2], HumanMessage)
        self.assertEqual(messages[2].additional_kwargs["legacy_sender"], "system")
        self.assertIsInstance(messages[3], HumanMessage)
        self.assertEqual(
            messages[3].additional_kwargs["legacy_sender"], "imported-agent"
        )
        self.assertFalse(any(isinstance(message, SystemMessage) for message in messages))

    def test_sequence_order_is_canonical_and_null_rows_merge_by_time_then_id(self):
        rows = [
            stored_event(5, sequence_no=2, sender="user", message="sequence-2",
                         created_at=NOW + timedelta(minutes=10), event_type="user_message"),
            stored_event(2, sequence_no=None, sender="user", message="legacy-early",
                         created_at=NOW - timedelta(minutes=1)),
            stored_event(1, sequence_no=1, sender="user", message="sequence-1",
                         created_at=NOW, event_type="user_message"),
            stored_event(4, sequence_no=None, sender="user", message="legacy-tie-2"),
            stored_event(3, sequence_no=None, sender="user", message="legacy-tie-1"),
            stored_event(6, sequence_no=None, sender="user", message="legacy-late",
                         created_at=NOW + timedelta(minutes=20)),
        ]

        messages = decode_history(rows)

        self.assertEqual(
            [message.content for message in messages],
            [
                "legacy-early",
                "sequence-1",
                "legacy-tie-1",
                "legacy-tie-2",
                "sequence-2",
                "legacy-late",
            ],
        )

    def test_sequence_order_wins_when_sequence_timestamps_regress(self):
        rows = [
            stored_event(2, sequence_no=2, sender="user", message="second",
                         created_at=NOW - timedelta(minutes=1), event_type="user_message"),
            stored_event(3, sequence_no=None, sender="user", message="legacy",
                         created_at=NOW + timedelta(minutes=1)),
            stored_event(1, sequence_no=1, sender="user", message="first",
                         created_at=NOW + timedelta(minutes=2), event_type="user_message"),
        ]

        messages = decode_history(rows)

        self.assertEqual(
            [message.content for message in messages],
            ["legacy", "first", "second"],
        )

    def test_tool_calls_results_and_errors_round_trip_with_multiple_calls(self):
        original = [
            AIMessage(
                content="I will check both.",
                tool_calls=[
                    {"id": "call-lookup", "name": "lookup", "args": {"q": "hours"}},
                    {"id": "call-status", "name": "status", "args": {"service": "booking"}},
                ],
            ),
            ToolMessage(
                content='{"open":true}',
                tool_call_id="call-status",
                name="status",
                artifact={"status": "available"},
            ),
            ToolMessage(
                content="Lookup failed.",
                tool_call_id="call-lookup",
                name="lookup",
                status="error",
                artifact={"code": "unavailable"},
            ),
            AIMessage(content="The lookup failed, but booking is available."),
        ]

        encoded = encode_messages(original, turn_id="turn-1")
        rows = [
            stored_event(
                index,
                sequence_no=index,
                created_at=NOW + timedelta(seconds=index),
                **event_data,
            )
            for index, event_data in enumerate(encoded, start=1)
        ]
        decoded = decode_history(rows)

        self.assertEqual(
            [message_to_dict(message) for message in decoded],
            [message_to_dict(message) for message in original],
        )
        self.assertEqual(encoded[0]["event_type"], "tool_call")
        self.assertEqual(encoded[0]["tool_calls"][1]["args"], {"service": "booking"})
        self.assertEqual(encoded[1]["event_type"], "tool_result")
        self.assertEqual(encoded[2]["event_type"], "tool_error")
        self.assertEqual(decoded[1].content, '{"open":true}')
        self.assertEqual(decoded[1].artifact, {"status": "available"})
        self.assertEqual(decoded[2].status, "error")
        self.assertEqual(decoded[2].artifact, {"code": "unavailable"})

    def test_tool_call_and_result_references_are_validated(self):
        valid_call = stored_event(
            1,
            sequence_no=1,
            sender="assistant",
            message="",
            event_type="tool_call",
            tool_calls=[{"id": "call-1", "name": "lookup", "args": {}}],
            turn_id="turn-1",
        )
        malformed_calls = (
            [{"name": "lookup", "args": {}}],
            [{"id": "call-1", "args": {}}],
            [{"id": "call-1", "name": "lookup", "args": []}],
            [{"id": "call-1", "name": "lookup", "args": {}, "type": "function"}],
            [{"id": "call-1", "name": "lookup", "args": {}, "raw_payload": {}}],
            [{"id": "call-1", "name": "lookup", "args": {"value": float("nan")}}],
            [
                {"id": "call-1", "name": "lookup", "args": {}},
                {"id": "call-1", "name": "lookup", "args": {}},
            ],
        )
        for calls in malformed_calls:
            with self.subTest(calls=calls):
                row = stored_event(
                    1,
                    sequence_no=1,
                    sender="assistant",
                    message="",
                    event_type="tool_call",
                    tool_calls=calls,
                )
                with self.assertRaises(HistoryCodecError):
                    decode_history([row])

        orphan = stored_event(
            2,
            sequence_no=1,
            sender="tool",
            message="result",
            event_type="tool_result",
            tool_call_id="missing",
            tool_name="lookup",
        )
        with self.assertRaises(HistoryCodecError):
            decode_history([orphan])

        mismatched_result = stored_event(
            2,
            sequence_no=2,
            sender="tool",
            message="result",
            event_type="tool_result",
            tool_call_id="call-1",
            tool_name="different-tool",
            turn_id="turn-1",
        )
        with self.assertRaises(HistoryCodecError):
            decode_history([valid_call, mismatched_result])

        incomplete = stored_event(
            1,
            sequence_no=1,
            sender="assistant",
            message="",
            event_type="tool_call",
            tool_calls=[{"id": "call-1", "name": "lookup", "args": {}}],
        )
        with self.assertRaises(HistoryCodecError):
            decode_history([incomplete])

        with self.assertRaises(HistoryCodecError):
            encode_messages(
                [ToolMessage(content="result", tool_call_id="orphan", name="lookup")]
            )

        with self.assertRaises(HistoryCodecError):
            encode_messages([ToolMessage(content="result", tool_call_id="missing-name")])

    def test_non_text_message_content_round_trips_in_existing_json_event_data(self):
        original = HumanMessage(content=[{"type": "text", "text": "Structured input"}])

        encoded = encode_messages([original])[0]
        decoded = decode_history(
            [
                stored_event(
                    1,
                    sequence_no=1,
                    created_at=NOW,
                    **encoded,
                )
            ]
        )

        self.assertEqual(message_to_dict(decoded[0]), message_to_dict(original))
        self.assertIsInstance(encoded["event_data"], dict)

    def test_system_messages_are_runtime_only_and_cannot_be_encoded(self):
        with self.assertRaises(HistoryCodecError):
            encode_messages([SystemMessage(content="runtime instructions")])

        legacy_system = decode_history(
            [stored_event(1, sequence_no=None, sender="system", message="Stored text")]
        )
        self.assertEqual(len(legacy_system), 1)
        self.assertIsInstance(legacy_system[0], HumanMessage)


class AgentHistoryIntegrationTests(unittest.TestCase):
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
                ConversationMessage.__table__,
                ConversationTurn.__table__,
                ConversationToolOperation.__table__,
            ],
        )
        self.now = datetime.now(timezone.utc)
        with Session(self.engine) as db:
            db.add(
                Business(
                    id=1,
                    slug="history-codec",
                    public_slug="history-codec",
                    name="History Codec",
                    industry="Testing",
                    phone="111",
                    email="history@example.test",
                )
            )
            db.flush()
            session = ConversationSession(
                id=1,
                business_id=1,
                channel="web",
                status="active",
                started_at=self.now,
                last_activity_at=self.now,
                expires_at=self.now + timedelta(hours=1),
            )
            db.add(session)
            db.flush()
            db.add_all(
                [
                    ConversationMessage(
                        id=1,
                        session_id=1,
                        sender="user",
                        message="Earlier question",
                        sequence_no=1,
                        event_type="user_message",
                        created_at=self.now,
                    ),
                    ConversationMessage(
                        id=2,
                        session_id=1,
                        sender="system",
                        message="Legacy untrusted content",
                        sequence_no=2,
                        event_type="legacy_message",
                        created_at=self.now,
                    ),
                    ConversationMessage(
                        id=3,
                        session_id=1,
                        sender="assistant",
                        message="",
                        sequence_no=3,
                        event_type="tool_call",
                        tool_calls=[
                            {"id": "call-1", "name": "lookup", "args": {"q": "hours"}}
                        ],
                        tool_call_id="call-1",
                        tool_name="lookup",
                        turn_id="turn-1",
                        created_at=self.now,
                    ),
                    ConversationMessage(
                        id=4,
                        session_id=1,
                        sender="tool",
                        message="Open until five.",
                        sequence_no=4,
                        event_type="tool_result",
                        tool_call_id="call-1",
                        tool_name="lookup",
                        turn_id="turn-1",
                        created_at=self.now,
                    ),
                ]
            )
            db.commit()

    def tearDown(self):
        self.engine.dispose()

    def test_orchestrator_uses_codec_and_leaves_system_prompt_to_graph(self):
        class FakeGraph:
            def __init__(self):
                self.state = None
                self.config = None

            def invoke(self, state, config=None):
                self.state = state
                self.config = config
                return {
                    "messages": [
                        *state["messages"],
                        AIMessage(content="Mocked answer"),
                    ]
                }

        fake_graph = FakeGraph()
        original_agent = sys.modules.get("app.ai.agent")
        ai_package = sys.modules.get("app.ai")
        old_graph_attribute = getattr(ai_package, "graph", None) if ai_package else None
        fake_graph_module = ModuleType("app.ai.graph")
        fake_graph_module.reception_graph = fake_graph

        if original_agent is not None:
            agent_module = original_agent
            graph_patch = patch.object(agent_module, "reception_graph", fake_graph)
        else:
            graph_patch = patch.dict(
                sys.modules, {"app.ai.graph": fake_graph_module}
            )

        with graph_patch:
            if original_agent is None:
                agent_module = importlib.import_module("app.ai.agent")
            try:
                with Session(self.engine) as db:
                    from app.services.conversation_orchestrator import (
                        orchestrate_conversation,
                    )

                    session = db.get(ConversationSession, 1)
                    result = orchestrate_conversation(
                        db,
                        business_id=1,
                        channel="web",
                        session=session,
                        message="Current question",
                    )

                    messages = fake_graph.state["messages"]
                    self.assertEqual(
                        [type(message) for message in messages],
                        [HumanMessage, HumanMessage, AIMessage, ToolMessage, HumanMessage],
                    )
                    self.assertEqual(messages[0].content, "Earlier question")
                    self.assertEqual(messages[1].content, "Legacy untrusted content")
                    self.assertEqual(
                        messages[1].additional_kwargs["legacy_sender"], "system"
                    )
                    self.assertEqual(messages[2].tool_calls[0]["id"], "call-1")
                    self.assertEqual(messages[3].tool_call_id, "call-1")
                    self.assertFalse(
                        any(isinstance(message, SystemMessage) for message in messages)
                    )
                    self.assertEqual(result.response, "Mocked answer")
                    self.assertEqual(fake_graph.config, {"max_concurrency": 1})

                    persisted = db.scalars(
                        select(ConversationMessage)
                        .where(ConversationMessage.session_id == 1)
                        .order_by(ConversationMessage.sequence_no)
                    ).all()
                    self.assertEqual(
                        [(row.event_type, row.message) for row in persisted[-2:]],
                        [
                            ("user_message", "Current question"),
                            ("assistant_message", "Mocked answer"),
                        ],
                    )
            finally:
                if original_agent is None:
                    sys.modules.pop("app.ai.agent", None)
                    if ai_package is not None:
                        if old_graph_attribute is None:
                            ai_package.__dict__.pop("graph", None)
                        else:
                            ai_package.graph = old_graph_attribute


if __name__ == "__main__":
    unittest.main()
