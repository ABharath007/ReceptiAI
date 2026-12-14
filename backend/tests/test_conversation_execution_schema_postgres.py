"""Opt-in PostgreSQL migration verification for conversation execution tables.

The test uses a new ``receptiai_it_<uuid>`` schema on ``receptiai_test`` and
leaves the schema in place after the test.
"""

import os
from pathlib import Path
import unittest
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import make_url

from app.database.base import Base
from app.models.appointment import Appointment
from app.models.business import Business
from app.models.conversation_session import ConversationSession
from app.models.customer import Customer
from app.models.resource import Resource
from app.models.service import Service


BACKEND_ROOT = Path(__file__).resolve().parents[1]
ALEMBIC_CONFIG_PATH = BACKEND_ROOT / "alembic.ini"
PREVIOUS_REVISION = "20261210_06"
BASE_REVISION = "20261211_07"
CURRENT_REVISION = "20261214_11"


def _assert_dbapi_scope(dbapi_connection, expected_schema):
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("SELECT current_database(), current_schema()")
        database, schema = cursor.fetchone()
    finally:
        cursor.close()
        dbapi_connection.rollback()
    if database != "receptiai_test" or schema != expected_schema:
        raise RuntimeError(
            "PostgreSQL schema test connection escaped its verified scope."
        )


class ConversationExecutionPostgreSQLMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raw_url = os.getenv("RECEPTIAI_POSTGRES_TEST_URL")
        if not raw_url:
            raise unittest.SkipTest(
                "Set RECEPTIAI_POSTGRES_TEST_URL to run PostgreSQL migration tests."
            )
        try:
            url = make_url(raw_url)
        except Exception:
            raise RuntimeError("RECEPTIAI_POSTGRES_TEST_URL is invalid.") from None
        if url.get_backend_name() != "postgresql":
            raise RuntimeError("PostgreSQL migration tests require a PostgreSQL URL.")
        if url.database != "receptiai_test":
            raise RuntimeError(
                "PostgreSQL migration tests may connect only to receptiai_test."
            )
        if url.drivername != "postgresql+psycopg2":
            raise RuntimeError(
                "PostgreSQL migration tests require the psycopg2 driver."
            )

        cls._previous_database_url = os.environ.get("DATABASE_URL")
        cls._previous_dotenv_disabled = os.environ.get("PYTHON_DOTENV_DISABLED")
        os.environ["DATABASE_URL"] = raw_url
        os.environ["PYTHON_DOTENV_DISABLED"] = "1"
        cls.base_engine = create_engine(url, pool_size=1, max_overflow=0)
        cls.engine = None
        try:
            with cls.base_engine.begin() as connection:
                database = connection.execute(
                    text("SELECT current_database()")
                ).scalar_one()
                if database != "receptiai_test":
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
                    raise RuntimeError("Generated isolated schema already exists.")
                quoted_schema = connection.dialect.identifier_preparer.quote(
                    cls.test_schema
                )
                connection.exec_driver_sql(f"CREATE SCHEMA {quoted_schema}")

            isolated_query = dict(url.query)
            isolated_query["options"] = f"-csearch_path={cls.test_schema}"
            cls.engine = create_engine(
                url.set(query=isolated_query),
                pool_size=2,
                max_overflow=0,
            )

            def verify_checkout(dbapi_connection, _connection_record, _proxy):
                _assert_dbapi_scope(dbapi_connection, cls.test_schema)

            event.listen(cls.engine, "checkout", verify_checkout)
            with cls.engine.begin() as connection:
                cls._verify_connection(connection, cls.test_schema)
                Base.metadata.create_all(
                    bind=connection,
                    tables=[
                        Business.__table__,
                        Customer.__table__,
                        Resource.__table__,
                        Service.__table__,
                        Appointment.__table__,
                        ConversationSession.__table__,
                    ],
                )
                # appointment_services predates the migration chain; create it
                # in its pre-20261214_11 shape so the migration adds the
                # service-link uniqueness constraint itself.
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
                connection.exec_driver_sql(
                    """
                    CREATE TABLE conversation_messages (
                        id SERIAL PRIMARY KEY,
                        session_id INTEGER NOT NULL
                            REFERENCES conversation_sessions(id),
                        sender VARCHAR(50) NOT NULL,
                        message TEXT NOT NULL,
                        sequence_no INTEGER,
                        event_type VARCHAR(32) NOT NULL DEFAULT 'legacy_message',
                        tool_calls JSONB,
                        event_data JSONB,
                        tool_call_id VARCHAR(255),
                        tool_name VARCHAR(255),
                        turn_id VARCHAR(36),
                        idempotency_key VARCHAR(255),
                        provider_message_id VARCHAR(255),
                        created_at TIMESTAMPTZ DEFAULT now(),
                        CONSTRAINT uq_conversation_messages_session_sequence
                            UNIQUE (session_id, sequence_no),
                        CONSTRAINT uq_conversation_messages_session_idempotency
                            UNIQUE (session_id, idempotency_key),
                        CONSTRAINT uq_conversation_messages_session_provider_id
                            UNIQUE (session_id, provider_message_id)
                    )
                    """
                )
        except Exception:
            if cls.engine is not None:
                cls.engine.dispose()
            cls.base_engine.dispose()
            cls._restore_environment()
            raise

    @classmethod
    def tearDownClass(cls):
        try:
            if cls.engine is not None:
                cls.engine.dispose()
            cls.base_engine.dispose()
        finally:
            cls._restore_environment()

    @classmethod
    def _restore_environment(cls):
        if cls._previous_database_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = cls._previous_database_url
        if cls._previous_dotenv_disabled is None:
            os.environ.pop("PYTHON_DOTENV_DISABLED", None)
        else:
            os.environ["PYTHON_DOTENV_DISABLED"] = cls._previous_dotenv_disabled

    @classmethod
    def _verify_connection(cls, connection, expected_schema):
        database, schema = connection.execute(
            text("SELECT current_database(), current_schema()")
        ).one()
        if database != "receptiai_test" or schema != expected_schema:
            raise RuntimeError(
                "PostgreSQL schema test connection escaped its verified scope."
            )

    @classmethod
    def _run_alembic(cls, direction, revision):
        with cls.engine.begin() as connection:
            cls._verify_connection(connection, cls.test_schema)
            config = Config(str(ALEMBIC_CONFIG_PATH))
            config.set_main_option(
                "script_location",
                str(BACKEND_ROOT / "migrations"),
            )
            config.attributes["connection"] = connection
            getattr(command, direction)(config, revision)
            cls._verify_connection(connection, cls.test_schema)

    @classmethod
    def _assert_revision(cls, expected_revision):
        with cls.engine.connect() as connection:
            actual_revision = connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one()
        if actual_revision != expected_revision:
            raise AssertionError(
                f"Expected Alembic revision {expected_revision}, "
                f"got {actual_revision}."
            )

    def test_upgrade_constraints_indexes_and_isolated_downgrade(self):
        self._run_alembic("stamp", PREVIOUS_REVISION)
        self._assert_revision(PREVIOUS_REVISION)
        self._run_alembic("upgrade", CURRENT_REVISION)
        self._assert_revision(CURRENT_REVISION)

        with self.engine.connect() as connection:
            commit_guard_exists = connection.execute(
                text(
                    "SELECT EXISTS ("
                    "SELECT 1 FROM pg_trigger AS tr "
                    "JOIN pg_class AS tbl ON tbl.oid = tr.tgrelid "
                    "JOIN pg_namespace AS ns ON ns.oid = tbl.relnamespace "
                    "WHERE ns.nspname = :schema_name "
                    "AND tbl.relname = 'conversation_tool_operations' "
                    "AND tr.tgname = "
                    "'ck_conversation_tool_operations_commit_fence' "
                    "AND NOT tr.tgisinternal)"
                ),
                {"schema_name": self.test_schema},
            ).scalar_one()
            self.assertTrue(commit_guard_exists)
            commit_guard_function_exists = connection.execute(
                text(
                    "SELECT EXISTS ("
                    "SELECT 1 FROM pg_proc AS proc "
                    "JOIN pg_namespace AS ns ON ns.oid = proc.pronamespace "
                    "WHERE ns.nspname = :schema_name "
                    "AND proc.proname = "
                    "'enforce_conversation_tool_operation_commit_fence')"
                ),
                {"schema_name": self.test_schema},
            ).scalar_one()
            self.assertTrue(commit_guard_function_exists)
            inspector = inspect(connection)
            tables = set(inspector.get_table_names(schema=self.test_schema))
            self.assertIn("conversation_turns", tables)
            self.assertIn("conversation_tool_operations", tables)

            turn_columns = {
                column["name"]
                for column in inspector.get_columns(
                    "conversation_turns",
                    schema=self.test_schema,
                )
            }
            self.assertEqual(
                turn_columns,
                {
                    "id",
                    "business_id",
                    "session_id",
                    "idempotency_key_hash",
                    "request_hash",
                    "status",
                    "created_at",
                    "updated_at",
                    "completed_at",
                    "heartbeat_at",
                    "lease_expires_at",
                    "attempt_count",
                    "fencing_token",
                    "failure_code",
                },
            )
            operation_columns = {
                column["name"]
                for column in inspector.get_columns(
                    "conversation_tool_operations",
                    schema=self.test_schema,
                )
            }
            self.assertEqual(
                operation_columns,
                {
                    "id",
                    "business_id",
                    "session_id",
                    "turn_id",
                    "operation_key",
                    "tool_call_id",
                    "tool_name",
                    "argument_hash",
                    "claim_fencing_token",
                    "attempt_count",
                    "status",
                    "created_at",
                    "updated_at",
                    "completed_at",
                    "error_code",
                    "result_entity_type",
                    "result_entity_id",
                    "business_operation_key",
                    "canonical_request",
                    "result_snapshot",
                    "tool_call_refs",
                },
            )
            message_columns = {
                column["name"]
                for column in inspector.get_columns(
                    "conversation_messages",
                    schema=self.test_schema,
                )
            }
            self.assertIn("tool_operation_id", message_columns)

            turn_uniques = inspector.get_unique_constraints(
                "conversation_turns",
                schema=self.test_schema,
            )
            self.assertIn(
                "uq_conversation_turns_session_idempotency_hash",
                {constraint.get("name") for constraint in turn_uniques},
            )
            self.assertIn(
                "uq_conversation_turns_business_session_id",
                {constraint.get("name") for constraint in turn_uniques},
            )
            turn_checks = inspector.get_check_constraints(
                "conversation_turns",
                schema=self.test_schema,
            )
            self.assertEqual(
                {constraint.get("name") for constraint in turn_checks},
                {
                    "ck_conversation_turns_status",
                    "ck_conversation_turns_idempotency_hash_length",
                    "ck_conversation_turns_request_hash_length",
                    "ck_conversation_turns_attempt_count_positive",
                    "ck_conversation_turns_fencing_token_positive",
                    "ck_conversation_turns_terminal_timestamp",
                },
            )
            turn_foreign_keys = inspector.get_foreign_keys(
                "conversation_turns",
                schema=self.test_schema,
            )
            self.assertTrue(
                any(
                    foreign_key.get("constrained_columns")
                    == ["business_id", "session_id"]
                    and foreign_key.get("referred_table") == "conversation_sessions"
                    and foreign_key.get("referred_columns") == ["business_id", "id"]
                    for foreign_key in turn_foreign_keys
                )
            )

            operation_uniques = inspector.get_unique_constraints(
                "conversation_tool_operations",
                schema=self.test_schema,
            )
            self.assertIn(
                "uq_conversation_tool_operations_turn_key",
                {constraint.get("name") for constraint in operation_uniques},
            )
            self.assertIn(
                "uq_conversation_tool_operations_turn_call_id",
                {constraint.get("name") for constraint in operation_uniques},
            )
            self.assertIn(
                "uq_conversation_tool_operations_session_turn_id",
                {constraint.get("name") for constraint in operation_uniques},
            )
            self.assertIn(
                "uq_conversation_tool_operations_turn_business_key",
                {constraint.get("name") for constraint in operation_uniques},
            )
            operation_checks = inspector.get_check_constraints(
                "conversation_tool_operations",
                schema=self.test_schema,
            )
            self.assertEqual(
                {constraint.get("name") for constraint in operation_checks},
                {
                    "ck_conversation_tool_operations_status",
                    "ck_conversation_tool_operations_key_nonempty",
                    "ck_conversation_tool_operations_tool_nonempty",
                    "ck_conversation_tool_operations_argument_hash_length",
                    "ck_conversation_tool_operations_fencing_token_positive",
                    "ck_conversation_tool_operations_attempt_count_nonnegative",
                    "ck_conversation_tool_operations_result_reference_pair",
                    "ck_conversation_tool_operations_terminal_timestamp",
                    "ck_conversation_tool_operations_business_key_length",
                },
            )
            operation_foreign_keys = inspector.get_foreign_keys(
                "conversation_tool_operations",
                schema=self.test_schema,
            )
            self.assertTrue(
                any(
                    foreign_key.get("constrained_columns")
                    == ["business_id", "session_id", "turn_id"]
                    and foreign_key.get("referred_table") == "conversation_turns"
                    and foreign_key.get("referred_columns")
                    == ["business_id", "session_id", "id"]
                    for foreign_key in operation_foreign_keys
                )
            )
            operation_foreign_keys_for_events = inspector.get_foreign_keys(
                "conversation_messages",
                schema=self.test_schema,
            )
            self.assertTrue(
                any(
                    foreign_key.get("name")
                    == "fk_conversation_messages_tool_operation_scope"
                    and foreign_key.get("constrained_columns")
                    == ["session_id", "turn_id", "tool_operation_id"]
                    and foreign_key.get("referred_table")
                    == "conversation_tool_operations"
                    and foreign_key.get("referred_columns")
                    == ["session_id", "turn_id", "id"]
                    for foreign_key in operation_foreign_keys_for_events
                )
            )

            turn_indexes = {
                index.get("name")
                for index in inspector.get_indexes(
                    "conversation_turns",
                    schema=self.test_schema,
                )
                if not index.get("duplicates_constraint")
            }
            self.assertEqual(
                turn_indexes,
                {
                    "ix_conversation_turns_session_status",
                    "ix_conversation_turns_status_lease_expires",
                },
            )
            operation_indexes = {
                index.get("name")
                for index in inspector.get_indexes(
                    "conversation_tool_operations",
                    schema=self.test_schema,
                )
                if not index.get("duplicates_constraint")
            }
            self.assertEqual(
                operation_indexes,
                {"ix_conversation_tool_operations_turn_status"},
            )
            message_indexes = {
                index.get("name")
                for index in inspector.get_indexes(
                    "conversation_messages",
                    schema=self.test_schema,
                )
            }
            self.assertIn(
                "ix_conversation_messages_tool_operation",
                message_indexes,
            )

            exclusion_exists = connection.execute(
                text(
                    "SELECT EXISTS ("
                    "SELECT 1 FROM pg_constraint AS con "
                    "JOIN pg_class AS tbl ON tbl.oid = con.conrelid "
                    "JOIN pg_namespace AS ns ON ns.oid = tbl.relnamespace "
                    "WHERE ns.nspname = :schema_name "
                    "AND tbl.relname = 'appointments' "
                    "AND con.conname = 'excl_appointments_booked_no_overlap')"
                ),
                {"schema_name": self.test_schema},
            ).scalar_one()
            self.assertTrue(exclusion_exists)
            link_unique_exists = connection.execute(
                text(
                    "SELECT EXISTS ("
                    "SELECT 1 FROM pg_constraint AS con "
                    "JOIN pg_class AS tbl ON tbl.oid = con.conrelid "
                    "JOIN pg_namespace AS ns ON ns.oid = tbl.relnamespace "
                    "WHERE ns.nspname = :schema_name "
                    "AND tbl.relname = 'appointment_services' "
                    "AND con.conname = "
                    "'uq_appointment_services_appointment_service')"
                ),
                {"schema_name": self.test_schema},
            ).scalar_one()
            self.assertTrue(link_unique_exists)

        self._run_alembic("downgrade", BASE_REVISION)
        self._assert_revision(BASE_REVISION)
        with self.engine.connect() as connection:
            commit_guard_exists = connection.execute(
                text(
                    "SELECT EXISTS ("
                    "SELECT 1 FROM pg_trigger AS tr "
                    "JOIN pg_class AS tbl ON tbl.oid = tr.tgrelid "
                    "JOIN pg_namespace AS ns ON ns.oid = tbl.relnamespace "
                    "WHERE ns.nspname = :schema_name "
                    "AND tbl.relname = 'conversation_tool_operations' "
                    "AND tr.tgname = "
                    "'ck_conversation_tool_operations_commit_fence' "
                    "AND NOT tr.tgisinternal)"
                ),
                {"schema_name": self.test_schema},
            ).scalar_one()
            self.assertFalse(commit_guard_exists)
            commit_guard_function_exists = connection.execute(
                text(
                    "SELECT EXISTS ("
                    "SELECT 1 FROM pg_proc AS proc "
                    "JOIN pg_namespace AS ns ON ns.oid = proc.pronamespace "
                    "WHERE ns.nspname = :schema_name "
                    "AND proc.proname = "
                    "'enforce_conversation_tool_operation_commit_fence')"
                ),
                {"schema_name": self.test_schema},
            ).scalar_one()
            self.assertFalse(commit_guard_function_exists)
            inspector = inspect(connection)
            operation_columns = {
                column["name"]
                for column in inspector.get_columns(
                    "conversation_tool_operations",
                    schema=self.test_schema,
                )
            }
            message_columns = {
                column["name"]
                for column in inspector.get_columns(
                    "conversation_messages",
                    schema=self.test_schema,
                )
            }
            self.assertNotIn("tool_call_id", operation_columns)
            self.assertNotIn("claim_fencing_token", operation_columns)
            self.assertNotIn("attempt_count", operation_columns)
            self.assertNotIn("tool_operation_id", message_columns)
            operation_unique_names = {
                constraint.get("name")
                for constraint in inspector.get_unique_constraints(
                    "conversation_tool_operations",
                    schema=self.test_schema,
                )
            }
            self.assertIn(
                "uq_conversation_tool_operations_turn_key",
                operation_unique_names,
            )
            self.assertNotIn(
                "uq_conversation_tool_operations_turn_call_id",
                operation_unique_names,
            )
            self.assertNotIn(
                "uq_conversation_tool_operations_session_turn_id",
                operation_unique_names,
            )
            operation_check_names = {
                constraint.get("name")
                for constraint in inspector.get_check_constraints(
                    "conversation_tool_operations",
                    schema=self.test_schema,
                )
            }
            self.assertNotIn(
                "ck_conversation_tool_operations_fencing_token_positive",
                operation_check_names,
            )
            self.assertNotIn(
                "ck_conversation_tool_operations_attempt_count_nonnegative",
                operation_check_names,
            )
            self.assertNotIn(
                "fk_conversation_messages_tool_operation_scope",
                {
                    foreign_key.get("name")
                    for foreign_key in inspector.get_foreign_keys(
                        "conversation_messages",
                        schema=self.test_schema,
                    )
                },
            )
            self.assertNotIn(
                "ix_conversation_messages_tool_operation",
                {
                    index.get("name")
                    for index in inspector.get_indexes(
                        "conversation_messages",
                        schema=self.test_schema,
                    )
                },
            )
            self.assertIn(
                "conversation_tool_operations",
                inspect(connection).get_table_names(schema=self.test_schema),
            )
            exclusion_exists = connection.execute(
                text(
                    "SELECT EXISTS ("
                    "SELECT 1 FROM pg_constraint AS con "
                    "JOIN pg_class AS tbl ON tbl.oid = con.conrelid "
                    "JOIN pg_namespace AS ns ON ns.oid = tbl.relnamespace "
                    "WHERE ns.nspname = :schema_name "
                    "AND tbl.relname = 'appointments' "
                    "AND con.conname = 'excl_appointments_booked_no_overlap')"
                ),
                {"schema_name": self.test_schema},
            ).scalar_one()
            self.assertFalse(exclusion_exists)

        self._run_alembic("upgrade", CURRENT_REVISION)
        self._assert_revision(CURRENT_REVISION)
        self._run_alembic("downgrade", PREVIOUS_REVISION)
        self._assert_revision(PREVIOUS_REVISION)
        with self.engine.connect() as connection:
            tables = set(
                inspect(connection).get_table_names(schema=self.test_schema)
            )
            self.assertNotIn("conversation_turns", tables)
            self.assertNotIn("conversation_tool_operations", tables)
            self.assertIn("businesses", tables)
            self.assertIn("customers", tables)
            self.assertIn("conversation_sessions", tables)


if __name__ == "__main__":
    unittest.main()
