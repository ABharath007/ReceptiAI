import importlib.util
from pathlib import Path
import unittest

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import DateTime, create_engine, event, inspect, text
from sqlalchemy.dialects.postgresql import TIMESTAMP
from sqlalchemy.exc import IntegrityError


MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "versions"
    / "20261209_05_widget_verification_transactions.py"
)
SPEC = importlib.util.spec_from_file_location(
    "customer_verification_widget_migration", MIGRATION_PATH
)
MIGRATION = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MIGRATION)


class CustomerVerificationWidgetMigrationTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite+pysqlite:///:memory:")

        @event.listens_for(self.engine, "connect")
        def enable_foreign_keys(connection, _record):
            cursor = connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        with self.engine.begin() as connection:
            connection.execute(text("CREATE TABLE businesses (id INTEGER PRIMARY KEY)"))
            connection.execute(text(
                "CREATE TABLE conversation_sessions (id INTEGER PRIMARY KEY, business_id INTEGER NOT NULL)"
            ))

    def tearDown(self):
        self.engine.dispose()

    def _run_migration(self, operation):
        with self.engine.begin() as connection:
            context = MigrationContext.configure(connection)
            with Operations.context(context):
                operation()

    def test_upgrade_creates_indexed_transaction_table_and_downgrade_removes_it(self):
        self._run_migration(MIGRATION.upgrade)
        inspector = inspect(self.engine)
        self.assertIn("customer_verification_transactions", inspector.get_table_names())

        columns = {
            item["name"]: item
            for item in inspector.get_columns("customer_verification_transactions")
        }
        self.assertEqual(
            set(columns),
            {
                "transaction_id_hash",
                "session_id",
                "business_id",
                "channel",
                "phone_hash",
                "status",
                "created_at",
                "expires_at",
                "claimed_at",
                "consumed_at",
            },
        )
        self.assertFalse(columns["transaction_id_hash"]["nullable"])
        self.assertFalse(columns["phone_hash"]["nullable"])
        self.assertTrue(columns["claimed_at"]["nullable"])
        self.assertTrue(columns["consumed_at"]["nullable"])
        self.assertIn(
            "ck_customer_verification_transactions_status",
            {item["name"] for item in inspector.get_check_constraints("customer_verification_transactions")},
        )
        indexes = {item["name"] for item in inspector.get_indexes("customer_verification_transactions")}
        self.assertIn("ix_customer_verification_transactions_session_created", indexes)
        self.assertIn("ix_customer_verification_transactions_expiry", indexes)
        self.assertIn("ix_customer_verification_transactions_phone_created", indexes)
        self.assertIn("uq_customer_verification_transactions_pending_session", indexes)
        self.assertIn(
            MIGRATION.SESSION_UNIQUE_CONSTRAINT,
            {
                item.get("name")
                for item in inspector.get_unique_constraints("conversation_sessions")
            },
        )

        self._run_migration(MIGRATION.downgrade)
        inspector = inspect(self.engine)
        self.assertNotIn("customer_verification_transactions", inspector.get_table_names())
        self.assertNotIn(
            MIGRATION.SESSION_UNIQUE_CONSTRAINT,
            {
                item.get("name")
                for item in inspector.get_unique_constraints("conversation_sessions")
            },
        )

    def test_pending_session_index_allows_one_pending_and_multiple_terminal_rows(self):
        self._run_migration(MIGRATION.upgrade)
        with self.engine.begin() as connection:
            connection.execute(text("INSERT INTO businesses VALUES (1)"))
            connection.execute(text("INSERT INTO conversation_sessions VALUES (1, 1)"))
            connection.execute(text(
                "INSERT INTO customer_verification_transactions "
                "(transaction_id_hash, session_id, business_id, channel, phone_hash, status, expires_at) "
                "VALUES ('a', 1, 1, 'web', 'p1', 'pending', '2030-01-01')"
            ))
            with self.assertRaises(IntegrityError):
                with connection.begin_nested():
                    connection.execute(text(
                        "INSERT INTO customer_verification_transactions "
                        "(transaction_id_hash, session_id, business_id, channel, phone_hash, status, expires_at) "
                        "VALUES ('b', 1, 1, 'web', 'p2', 'pending', '2030-01-01')"
                    ))

        with self.engine.begin() as connection:
            connection.execute(text(
                "UPDATE customer_verification_transactions SET status='superseded' "
                "WHERE transaction_id_hash='a'"
            ))
            connection.execute(text(
                "INSERT INTO customer_verification_transactions "
                "(transaction_id_hash, session_id, business_id, channel, phone_hash, status, expires_at) "
                "VALUES ('b', 1, 1, 'web', 'p2', 'pending', '2030-01-01')"
            ))
        self._run_migration(MIGRATION.downgrade)

    def test_composite_foreign_key_rejects_business_session_mismatch(self):
        self._run_migration(MIGRATION.upgrade)
        with self.engine.begin() as connection:
            connection.execute(text("INSERT INTO businesses VALUES (1), (2)"))
            connection.execute(text("INSERT INTO conversation_sessions VALUES (1, 1)"))
            with self.assertRaises(IntegrityError):
                with connection.begin_nested():
                    connection.execute(text(
                        "INSERT INTO customer_verification_transactions "
                        "(transaction_id_hash, session_id, business_id, channel, phone_hash, status, expires_at) "
                        "VALUES ('mismatch', 1, 2, 'web', 'p1', 'pending', '2030-01-01')"
                    ))

    def test_documented_create_all_then_alembic_upgrade_is_safe(self):
        # init_db() is Base.metadata.create_all(); use its complete registered
        # metadata with an in-memory connection, then execute revision 05.
        import app.database.init_db  # noqa: F401 - registers every production model.
        from app.database.base import Base

        bootstrap_engine = create_engine("sqlite+pysqlite:///:memory:")
        try:
            with bootstrap_engine.begin() as connection:
                Base.metadata.create_all(bind=connection)
                context = MigrationContext.configure(connection)
                with Operations.context(context):
                    MIGRATION.upgrade()

            inspector = inspect(bootstrap_engine)
            self.assertIn("customer_verification_transactions", inspector.get_table_names())
            fk_list = inspector.get_foreign_keys("customer_verification_transactions")
            self.assertTrue(any(
                fk.get("name") == "fk_customer_verification_transactions_business_session"
                and fk.get("constrained_columns") == ["business_id", "session_id"]
                and fk.get("referred_columns") == ["business_id", "id"]
                for fk in fk_list
            ))
            self.assertTrue(any(
                item.get("name") == "uq_conversation_sessions_business_id_id"
                for item in inspector.get_unique_constraints("conversation_sessions")
            ))
        finally:
            bootstrap_engine.dispose()

    def test_create_all_then_upgrade_rejects_incompatible_existing_widget_table(self):
        with self.engine.begin() as connection:
            connection.execute(text(
                "CREATE TABLE customer_verification_transactions (id INTEGER PRIMARY KEY)"
            ))
            context = MigrationContext.configure(connection)
            with Operations.context(context):
                with self.assertRaisesRegex(RuntimeError, "incompatible"):
                    MIGRATION.upgrade()

    def test_existing_session_unique_key_survives_downgrade(self):
        with self.engine.begin() as connection:
            connection.execute(text(
                "CREATE UNIQUE INDEX uq_conversation_sessions_business_id_id "
                "ON conversation_sessions (business_id, id)"
            ))

        self._run_migration(MIGRATION.upgrade)
        self._run_migration(MIGRATION.downgrade)

        indexes = {
            item["name"] for item in inspect(self.engine).get_indexes("conversation_sessions")
        }
        self.assertIn("uq_conversation_sessions_business_id_id", indexes)

    def test_timestamp_and_status_check_validation_accepts_sqlite_and_postgresql_forms(self):
        self.assertTrue(
            MIGRATION._column_type_matches(
                DateTime(timezone=True), DateTime, timezone=True
            )
        )
        self.assertTrue(
            MIGRATION._column_type_matches(
                TIMESTAMP(timezone=True), DateTime, timezone=True
            )
        )
        self.assertFalse(
            MIGRATION._column_type_matches(
                TIMESTAMP(timezone=False), DateTime, timezone=True
            )
        )
        sqlite_check = (
            "status IN ('pending', 'verifying', 'consumed', 'failed', "
            "'expired', 'superseded')"
        )
        postgresql_check = (
            "(((status)::text = ANY ((ARRAY["
            "'pending'::character varying, 'verifying'::character varying, "
            "'consumed'::character varying, 'failed'::character varying, "
            "'expired'::character varying, 'superseded'::character varying"
            "]::text[]))))"
        )
        postgresql_character_varying_check = (
            "(status)::character varying = ANY (ARRAY["
            "'pending'::character varying, 'verifying'::character varying, "
            "'consumed'::character varying, 'failed'::character varying, "
            "'expired'::character varying, 'superseded'::character varying"
            "]::character varying[])"
        )
        invalid_checks = (
            sqlite_check + " OR true",
            sqlite_check.replace("IN", "NOT IN"),
            postgresql_check.replace(
                "'superseded'::character varying",
                "'superseded'::character varying, 'unexpected'::character varying",
            ),
        )
        self.assertTrue(MIGRATION._status_check_matches(sqlite_check))
        self.assertTrue(MIGRATION._status_check_matches(postgresql_check))
        self.assertTrue(
            MIGRATION._status_check_matches(postgresql_character_varying_check)
        )
        for expression in invalid_checks:
            with self.subTest(expression=expression):
                self.assertFalse(MIGRATION._status_check_matches(expression))

    def test_pending_partial_index_validates_postgresql_inspector_predicates(self):
        inspector_index = {
            "unique": True,
            "column_names": ["session_id"],
            "dialect_options": {
                "postgresql_where": "((status)::text = 'pending'::text)",
                "postgresql_include": [],
            },
        }
        self.assertTrue(
            MIGRATION._pending_session_index_matches(
                inspector_index, "postgresql"
            )
        )

        character_varying_index = {
            **inspector_index,
            "dialect_options": {
                "postgresql_where": (
                    "(((status)::character varying) = "
                    "('pending'::character varying))"
                ),
                "postgresql_include": [],
            },
        }
        self.assertTrue(
            MIGRATION._pending_session_index_matches(
                character_varying_index, "postgresql"
            )
        )

        sqlite_index = {
            "unique": True,
            "column_names": ["session_id"],
            "dialect_options": {"sqlite_where": "status = 'pending'"},
        }
        self.assertTrue(
            MIGRATION._pending_session_index_matches(sqlite_index, "sqlite")
        )

        invalid_indexes = (
            {
                **inspector_index,
                "column_names": ["business_id"],
            },
            {
                **inspector_index,
                "dialect_options": {},
            },
            {
                **inspector_index,
                "dialect_options": {
                    "postgresql_where": "((status)::text = 'failed'::text)",
                },
            },
            {
                **inspector_index,
                "dialect_options": {
                    "postgresql_where": (
                        "((status)::text = 'pending'::text) OR true"
                    ),
                },
            },
            {
                **inspector_index,
                "dialect_options": {
                    "sqlite_where": "status = 'pending'",
                },
            },
        )
        for index in invalid_indexes:
            with self.subTest(index=index):
                self.assertFalse(
                    MIGRATION._pending_session_index_matches(index, "postgresql")
                )


if __name__ == "__main__":
    unittest.main()
