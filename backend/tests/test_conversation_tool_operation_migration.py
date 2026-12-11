import importlib.util
from pathlib import Path
import unittest

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, event, inspect, text


MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "versions"
    / "20261211_08_tool_operation_fencing_events.py"
)
SPEC = importlib.util.spec_from_file_location(
    "conversation_tool_operation_migration",
    MIGRATION_PATH,
)
MIGRATION = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MIGRATION)
COMMIT_FENCE_MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "versions"
    / "20261211_09_tool_operation_commit_fence.py"
)
COMMIT_FENCE_SPEC = importlib.util.spec_from_file_location(
    "conversation_tool_operation_commit_fence_migration",
    COMMIT_FENCE_MIGRATION_PATH,
)
COMMIT_FENCE_MIGRATION = importlib.util.module_from_spec(COMMIT_FENCE_SPEC)
COMMIT_FENCE_SPEC.loader.exec_module(COMMIT_FENCE_MIGRATION)


class ConversationToolOperationMigrationTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite+pysqlite:///:memory:")

        @event.listens_for(self.engine, "connect")
        def enable_foreign_keys(connection, _record):
            cursor = connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        with self.engine.begin() as connection:
            connection.execute(text("CREATE TABLE conversation_sessions (id INTEGER PRIMARY KEY)"))
            connection.execute(
                text(
                    "CREATE TABLE conversation_turns ("
                    "id VARCHAR(36) PRIMARY KEY, business_id INTEGER NOT NULL, "
                    "session_id INTEGER NOT NULL, UNIQUE (business_id, session_id, id))"
                )
            )
            connection.execute(
                text(
                    "CREATE TABLE conversation_tool_operations ("
                    "id VARCHAR(36) PRIMARY KEY, business_id INTEGER NOT NULL, "
                    "session_id INTEGER NOT NULL, turn_id VARCHAR(36) NOT NULL, "
                    "operation_key VARCHAR(128) NOT NULL, tool_name VARCHAR(100) NOT NULL, "
                    "argument_hash VARCHAR(64) NOT NULL, status VARCHAR(16) NOT NULL "
                    "DEFAULT 'pending', created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
                    "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
                    "completed_at DATETIME, error_code VARCHAR(64), "
                    "result_entity_type VARCHAR(64), result_entity_id VARCHAR(64), "
                    "CONSTRAINT fk_conversation_tool_operations_turn_scope "
                    "FOREIGN KEY (business_id, session_id, turn_id) "
                    "REFERENCES conversation_turns (business_id, session_id, id), "
                    "CONSTRAINT uq_conversation_tool_operations_turn_key "
                    "UNIQUE (turn_id, operation_key), "
                    "CONSTRAINT ck_conversation_tool_operations_status CHECK "
                    "(status IN ('pending', 'running', 'succeeded', 'failed', 'uncertain')), "
                    "CONSTRAINT ck_conversation_tool_operations_key_nonempty "
                    "CHECK (length(operation_key) > 0), "
                    "CONSTRAINT ck_conversation_tool_operations_tool_nonempty "
                    "CHECK (length(tool_name) > 0), "
                    "CONSTRAINT ck_conversation_tool_operations_argument_hash_length "
                    "CHECK (length(argument_hash) = 64), "
                    "CONSTRAINT ck_conversation_tool_operations_result_reference_pair "
                    "CHECK ((result_entity_type IS NULL AND result_entity_id IS NULL) OR "
                    "(result_entity_type IS NOT NULL AND result_entity_id IS NOT NULL)), "
                    "CONSTRAINT ck_conversation_tool_operations_terminal_timestamp "
                    "CHECK (status NOT IN ('succeeded', 'failed') OR completed_at IS NOT NULL))"
                )
            )
            connection.execute(
                text(
                    "CREATE TABLE conversation_messages ("
                    "id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL, "
                    "sender VARCHAR(50) NOT NULL, message TEXT NOT NULL, "
                    "sequence_no INTEGER, event_type VARCHAR(32) NOT NULL "
                    "DEFAULT 'legacy_message', tool_calls JSON, event_data JSON, "
                    "tool_call_id VARCHAR(255), tool_name VARCHAR(255), "
                    "turn_id VARCHAR(36), idempotency_key VARCHAR(255), "
                    "provider_message_id VARCHAR(255), created_at DATETIME "
                    "DEFAULT CURRENT_TIMESTAMP, "
                    "CONSTRAINT fk_conversation_messages_session FOREIGN KEY (session_id) "
                    "REFERENCES conversation_sessions (id), "
                    "CONSTRAINT uq_conversation_messages_session_sequence "
                    "UNIQUE (session_id, sequence_no), "
                    "CONSTRAINT uq_conversation_messages_session_idempotency "
                    "UNIQUE (session_id, idempotency_key), "
                    "CONSTRAINT uq_conversation_messages_session_provider_id "
                    "UNIQUE (session_id, provider_message_id))"
                )
            )

    def tearDown(self):
        self.engine.dispose()

    def _run_migration(self, operation):
        with self.engine.begin() as connection:
            context = MigrationContext.configure(connection)
            with Operations.context(context):
                operation()

    def test_upgrade_adds_fenced_operation_event_link_and_downgrade_removes_only_it(self):
        self._run_migration(MIGRATION.upgrade)
        self._run_migration(COMMIT_FENCE_MIGRATION.upgrade)
        inspector = inspect(self.engine)
        operation_columns = {
            column["name"]
            for column in inspector.get_columns("conversation_tool_operations")
        }
        message_columns = {
            column["name"]
            for column in inspector.get_columns("conversation_messages")
        }
        self.assertTrue(
            {"tool_call_id", "claim_fencing_token", "attempt_count"}
            .issubset(operation_columns)
        )
        self.assertIn("tool_operation_id", message_columns)
        self.assertIn(
            "fk_conversation_messages_tool_operation_scope",
            {
                foreign_key.get("name")
                for foreign_key in inspector.get_foreign_keys("conversation_messages")
            },
        )
        self.assertIn(
            "ix_conversation_messages_tool_operation",
            {index.get("name") for index in inspector.get_indexes("conversation_messages")},
        )

        self._run_migration(COMMIT_FENCE_MIGRATION.downgrade)
        self._run_migration(MIGRATION.downgrade)
        inspector = inspect(self.engine)
        operation_columns = {
            column["name"]
            for column in inspector.get_columns("conversation_tool_operations")
        }
        message_columns = {
            column["name"]
            for column in inspector.get_columns("conversation_messages")
        }
        self.assertTrue(
            {"tool_call_id", "claim_fencing_token", "attempt_count"}
            .isdisjoint(operation_columns)
        )
        self.assertNotIn("tool_operation_id", message_columns)
        self.assertIn("conversation_turns", inspector.get_table_names())
        self.assertIn("conversation_tool_operations", inspector.get_table_names())
        self.assertIn("uq_conversation_tool_operations_turn_key", {
            constraint.get("name")
            for constraint in inspector.get_unique_constraints(
                "conversation_tool_operations"
            )
        })


if __name__ == "__main__":
    unittest.main()
