"""Opt-in PostgreSQL migration verification for revision 20261209_05.

Each run creates six new isolated ``receptiai_it_<uuid>`` schemas and leaves
them in place. The suite snapshots public-schema objects and row counts before
creating those schemas and compares the snapshot after all tests finish.
"""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import os
import unittest
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database.base import Base
import app.database.init_db  # noqa: F401 - registers all production metadata.
from app.models.business import Business
from app.models.conversation_session import ConversationSession
from app.models.customer_verification_transaction import CustomerVerificationTransaction


BACKEND_ROOT = Path(__file__).resolve().parents[1]
ALEMBIC_CONFIG_PATH = BACKEND_ROOT / "alembic.ini"
PREVIOUS_REVISION = "20261208_04"
CURRENT_REVISION = "20261209_05"
SESSION_UNIQUE_CONSTRAINT = "uq_conversation_sessions_business_id_id"

LEGACY_BASELINE_DDL = (
    """
    CREATE TABLE businesses (
        id SERIAL PRIMARY KEY,
        name VARCHAR(255) NOT NULL,
        industry VARCHAR(100) NOT NULL,
        phone VARCHAR(20) NOT NULL,
        email VARCHAR(255) NOT NULL,
        address VARCHAR(500),
        verification_status VARCHAR(50) NOT NULL DEFAULT 'PENDING',
        created_at TIMESTAMP,
        updated_at TIMESTAMP
    )
    """,
    """
    CREATE TABLE customers (
        id SERIAL PRIMARY KEY,
        business_id INTEGER NOT NULL,
        name VARCHAR(255) NOT NULL,
        phone VARCHAR(20) NOT NULL,
        email VARCHAR(255),
        created_at TIMESTAMP,
        FOREIGN KEY (business_id) REFERENCES businesses(id)
    )
    """,
    """
    CREATE TABLE conversation_sessions (
        id SERIAL PRIMARY KEY,
        business_id INTEGER NOT NULL,
        customer_id INTEGER NOT NULL,
        started_at TIMESTAMP,
        ended_at TIMESTAMP,
        FOREIGN KEY (business_id) REFERENCES businesses(id),
        FOREIGN KEY (customer_id) REFERENCES customers(id)
    )
    """,
    """
    CREATE TABLE conversation_messages (
        id SERIAL PRIMARY KEY,
        session_id INTEGER NOT NULL,
        sender VARCHAR(50) NOT NULL,
        message TEXT NOT NULL,
        created_at TIMESTAMP,
        FOREIGN KEY (session_id) REFERENCES conversation_sessions(id)
    )
    """,
    """
    CREATE TABLE conversation_summaries (
        id SERIAL PRIMARY KEY,
        session_id INTEGER NOT NULL,
        summary TEXT NOT NULL,
        created_at TIMESTAMP,
        FOREIGN KEY (session_id) REFERENCES conversation_sessions(id)
    )
    """,
)


def _assert_dbapi_connection_scope(connection, expected_database, expected_schema):
    cursor = connection.cursor()
    try:
        cursor.execute("SELECT current_database(), current_schema()")
        database, schema = cursor.fetchone()
    finally:
        cursor.close()
        connection.rollback()
    if database != expected_database or schema != expected_schema:
        raise RuntimeError(
            "PostgreSQL connection escaped its verified database/schema scope."
        )


def _install_connection_guard(engine, expected_schema):
    def verify_checkout(dbapi_connection, _connection_record, _connection_proxy):
        _assert_dbapi_connection_scope(
            dbapi_connection, "receptiai_test", expected_schema
        )

    event.listen(engine, "checkout", verify_checkout)


def _public_schema_snapshot(connection):
    """Capture public objects, relevant definitions, and table row counts."""
    relation_rows = connection.execute(text(
        "SELECT c.relkind, c.relname, c.relpersistence, "
        "CASE WHEN c.relkind IN ('v', 'm') THEN pg_get_viewdef(c.oid, true) "
        "WHEN c.relkind IN ('i', 'I') THEN pg_get_indexdef(c.oid) "
        "ELSE NULL END AS definition "
        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relkind IN ('r','p','v','m','S','i','I','f') "
        "ORDER BY c.relkind, c.relname"
    )).all()
    relations = tuple(tuple(row) for row in relation_rows)

    columns = tuple(tuple(row) for row in connection.execute(text(
        "SELECT c.relname, a.attnum, a.attname, pg_catalog.format_type(a.atttypid, a.atttypmod), "
        "a.attnotnull, COALESCE(pg_get_expr(d.adbin, d.adrelid), ''), "
        "a.attidentity, a.attgenerated "
        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_attribute a ON a.attrelid = c.oid "
        "LEFT JOIN pg_attrdef d ON d.adrelid = c.oid AND d.adnum = a.attnum "
        "WHERE n.nspname = 'public' AND c.relkind IN ('r','p') "
        "AND a.attnum > 0 AND NOT a.attisdropped ORDER BY c.relname, a.attnum"
    )).all())

    constraints = tuple(tuple(row) for row in connection.execute(text(
        "SELECT r.relname, con.conname, con.contype, pg_get_constraintdef(con.oid, true), con.convalidated "
        "FROM pg_constraint con JOIN pg_class r ON r.oid = con.conrelid "
        "JOIN pg_namespace n ON n.oid = r.relnamespace "
        "WHERE n.nspname = 'public' ORDER BY r.relname, con.conname"
    )).all())

    triggers = tuple(tuple(row) for row in connection.execute(text(
        "SELECT r.relname, t.tgname, t.tgenabled, pg_get_triggerdef(t.oid, true) "
        "FROM pg_trigger t JOIN pg_class r ON r.oid = t.tgrelid "
        "JOIN pg_namespace n ON n.oid = r.relnamespace "
        "WHERE n.nspname = 'public' AND NOT t.tgisinternal ORDER BY r.relname, t.tgname"
    )).all())

    sequences = tuple(tuple(row) for row in connection.execute(text(
        "SELECT s.schemaname, s.sequencename, s.data_type, s.start_value, s.min_value, "
        "s.max_value, s.increment_by, s.cycle, s.cache_size "
        "FROM pg_sequences s WHERE s.schemaname = 'public' "
        "ORDER BY s.sequencename"
    )).all())

    preparer = connection.dialect.identifier_preparer
    row_counts = []
    for kind, name, _persistence, _definition in relation_rows:
        if kind not in {"r", "p"}:
            continue
        qualified = f"public.{preparer.quote(name)}"
        count = connection.exec_driver_sql(f"SELECT count(*) FROM {qualified}").scalar_one()
        row_counts.append((name, int(count)))

    return {
        "relations": relations,
        "columns": columns,
        "constraints": constraints,
        "triggers": triggers,
        "sequences": sequences,
        "row_counts": tuple(sorted(row_counts)),
    }


def _schema_inventory(connection, schema):
    """Return a structural inventory of one isolated schema."""
    inspector = inspect(connection)
    result = {}
    for table in sorted(inspector.get_table_names(schema=schema)):
        result[table] = {
            "columns": tuple(
                (col["name"], str(col["type"]), col["nullable"], str(col.get("default")))
                for col in inspector.get_columns(table, schema=schema)
            ),
            "primary_key": inspector.get_pk_constraint(table, schema=schema),
            "unique_constraints": tuple(sorted(
                (item.get("name"), tuple(item.get("column_names") or ()))
                for item in inspector.get_unique_constraints(table, schema=schema)
            )),
            "checks": tuple(sorted(
                (item.get("name"), " ".join((item.get("sqltext") or "").split()))
                for item in inspector.get_check_constraints(table, schema=schema)
            )),
            "indexes": tuple(sorted(
                (
                    item.get("name"), item.get("unique"),
                    tuple(item.get("column_names") or ()),
                    tuple(sorted((key, str(value)) for key, value in item.get("dialect_options", {}).items())),
                )
                for item in inspector.get_indexes(table, schema=schema)
            )),
            "foreign_keys": tuple(sorted(
                (
                    item.get("name"), tuple(item.get("constrained_columns") or ()),
                    item.get("referred_schema"), item.get("referred_table"),
                    tuple(item.get("referred_columns") or ()),
                )
                for item in inspector.get_foreign_keys(table, schema=schema)
            )),
        }
    return result


class CustomerVerificationWidgetPostgreSQLMigrationTests(unittest.TestCase):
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
            raise RuntimeError("PostgreSQL migration tests may connect only to receptiai_test.")
        if url.drivername != "postgresql+psycopg2":
            raise RuntimeError("PostgreSQL migration tests require the psycopg2 driver.")

        cls.base_engine = create_engine(url, pool_size=2, max_overflow=0)
        _install_connection_guard(cls.base_engine, "public")
        cls.schemas = {}
        cls.engines = {}
        try:
            with cls.base_engine.connect() as connection:
                cls._verify_connection(connection, "public")
                cls.public_before = _public_schema_snapshot(connection)

            # A new schema per scenario means every test starts from a unique,
            # private namespace. These schemas are intentionally preserved.
            scenarios = (
                "fresh",
                "create_all",
                "incompatible",
                "downgrade",
                "constraints",
                "preexisting_constraint",
            )
            for scenario in scenarios:
                schema = f"receptiai_it_{uuid4().hex}"
                with cls.base_engine.begin() as connection:
                    cls._verify_connection(connection, "public")
                    exists = connection.execute(
                        text("SELECT EXISTS (SELECT 1 FROM information_schema.schemata "
                             "WHERE schema_name = :name)"),
                        {"name": schema},
                    ).scalar_one()
                    if exists:
                        raise RuntimeError("Generated isolated schema already exists.")
                    quoted = connection.dialect.identifier_preparer.quote(schema)
                    connection.exec_driver_sql(f"CREATE SCHEMA {quoted}")
                cls.schemas[scenario] = schema
                print(f"PostgreSQL migration test schema ({scenario}): {schema}")

                isolated_query = dict(url.query)
                isolated_query["options"] = f"-csearch_path={schema}"
                isolated_engine = create_engine(
                    url.set(query=isolated_query),
                    pool_size=2,
                    max_overflow=0,
                )
                _install_connection_guard(isolated_engine, schema)
                cls.engines[scenario] = isolated_engine
                with isolated_engine.connect() as connection:
                    cls._verify_connection(connection, schema)
        except Exception:
            for engine in cls.engines.values():
                engine.dispose()
            cls.base_engine.dispose()
            raise

    @classmethod
    def tearDownClass(cls):
        try:
            with cls.base_engine.connect() as connection:
                after = _public_schema_snapshot(connection)
            if after != cls.public_before:
                raise AssertionError(
                    "Public schema snapshot changed during PostgreSQL migration tests."
                )
            print("Public schema before/after snapshot: unchanged")
        finally:
            for engine in cls.engines.values():
                engine.dispose()
            cls.base_engine.dispose()

    @classmethod
    def _connection(cls, scenario):
        return cls.engines[scenario].connect()

    @classmethod
    def _verify_connection(cls, connection, expected_schema):
        database, schema = connection.execute(
            text("SELECT current_database(), current_schema()")
        ).one()
        if database != "receptiai_test" or schema != expected_schema:
            raise RuntimeError(
                "PostgreSQL connection escaped its verified database/schema scope."
            )

    @classmethod
    def _prepare_previous_revision(cls, scenario):
        with cls.engines[scenario].begin() as connection:
            cls._verify_connection(connection, cls.schemas[scenario])
            for statement in LEGACY_BASELINE_DDL:
                connection.exec_driver_sql(statement)
            connection.execute(
                text(
                    "INSERT INTO businesses "
                    "(id, name, industry, phone, email, verification_status) "
                    "VALUES (1, 'Migration Business', 'Testing', '111', "
                    "'migration@example.test', 'PENDING')"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO customers (id, business_id, name, phone) "
                    "VALUES (1, 1, 'Legacy Customer', '100')"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO conversation_sessions "
                    "(id, business_id, customer_id, started_at) "
                    "VALUES (1, 1, 1, '2026-01-01 09:00:00')"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO conversation_messages "
                    "(id, session_id, sender, message, created_at) "
                    "VALUES (1, 1, 'user', 'Legacy message', '2026-01-01 09:01:00')"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO conversation_summaries (id, session_id, summary) "
                    "VALUES (1, 1, 'Legacy summary')"
                )
            )
            for table in (
                "businesses",
                "customers",
                "conversation_sessions",
                "conversation_messages",
                "conversation_summaries",
            ):
                connection.exec_driver_sql(
                    f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), "
                    f"(SELECT MAX(id) FROM {table}), true)"
                )
        cls._run_alembic(scenario, "upgrade", PREVIOUS_REVISION)
        cls._assert_revision(scenario, PREVIOUS_REVISION)

    @classmethod
    def _run_alembic(cls, scenario, direction, revision):
        with cls.engines[scenario].begin() as connection:
            cls._verify_connection(connection, cls.schemas[scenario])
            config = Config(str(ALEMBIC_CONFIG_PATH))
            config.set_main_option(
                "script_location", str(BACKEND_ROOT / "migrations")
            )
            config.attributes["connection"] = connection
            getattr(command, direction)(config, revision)
            cls._verify_connection(connection, cls.schemas[scenario])

    @classmethod
    def _assert_revision(cls, scenario, expected_revision):
        with cls._connection(scenario) as connection:
            cls._verify_connection(connection, cls.schemas[scenario])
            actual_revision = connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one()
        if actual_revision != expected_revision:
            raise AssertionError(
                f"Expected Alembic revision {expected_revision}, got {actual_revision}."
            )

    def test_fresh_previous_revision_upgrade_creates_expected_widget_schema(self):
        scenario = "fresh"
        self._prepare_previous_revision(scenario)
        self._run_alembic(scenario, "upgrade", CURRENT_REVISION)
        self._assert_revision(scenario, CURRENT_REVISION)
        schema = self.schemas[scenario]
        with self._connection(scenario) as connection:
            self._verify_connection(connection, schema)
            inventory = _schema_inventory(connection, schema)
            self.assertIn("customer_verification_transactions", inventory)
            table = inventory["customer_verification_transactions"]
            self.assertEqual(
                {col[0] for col in table["columns"]},
                {
                    "transaction_id_hash", "session_id", "business_id", "channel",
                    "phone_hash", "status", "created_at", "expires_at", "claimed_at", "consumed_at",
                },
            )
            indexes = {item[0]: item for item in table["indexes"]}
            self.assertEqual(
                set(indexes),
                {
                    "ix_customer_verification_transactions_session_created",
                    "ix_customer_verification_transactions_expiry",
                    "ix_customer_verification_transactions_phone_created",
                    "uq_customer_verification_transactions_pending_session",
                },
            )
            self.assertIn(
                "ck_customer_verification_transactions_status",
                {item[0] for item in table["checks"]},
            )
            self.assertIn(
                "fk_customer_verification_transactions_business_session",
                {item[0] for item in table["foreign_keys"]},
            )
            self.assertTrue(any(
                item[1] == ("business_id", "session_id")
                and item[3] == "conversation_sessions"
                and item[4] == ("business_id", "id")
                for item in table["foreign_keys"]
            ))
            self.assertTrue(any(
                item[1] == ("business_id",)
                and item[3] == "businesses"
                and item[4] == ("id",)
                for item in table["foreign_keys"]
            ))
            session_constraints = inspect(connection).get_unique_constraints(
                "conversation_sessions", schema=schema
            )
            self.assertIn(
                "uq_conversation_sessions_business_id_id_20261209_05",
                {item.get("name") for item in session_constraints},
            )

    def test_postgresql_composite_fk_and_pending_uniqueness_are_enforced(self):
        scenario = "constraints"
        self._prepare_previous_revision(scenario)
        self._run_alembic(scenario, "upgrade", CURRENT_REVISION)
        self._assert_revision(scenario, CURRENT_REVISION)
        now = datetime.now(timezone.utc)
        with Session(self.engines[scenario]) as db:
            self._verify_connection(db.connection(), self.schemas[scenario])
            business_a = Business(
                slug=f"mig-{uuid4().hex}", name="Migration A", industry="Test",
                phone="111", email=f"{uuid4().hex}@example.test",
            )
            business_b = Business(
                slug=f"mig-{uuid4().hex}", name="Migration B", industry="Test",
                phone="222", email=f"{uuid4().hex}@example.test",
            )
            db.add_all([business_a, business_b])
            db.flush()
            session = ConversationSession(business_id=business_a.id, channel="web")
            db.add(session)
            db.flush()
            first = CustomerVerificationTransaction(
                transaction_id_hash="a" * 64, session_id=session.id,
                business_id=business_a.id, channel="web", phone_hash="f" * 64,
                status="pending", expires_at=now + timedelta(minutes=5),
            )
            db.add(first)
            db.commit()

            db.add(CustomerVerificationTransaction(
                transaction_id_hash="b" * 64, session_id=session.id,
                business_id=business_a.id, channel="web", phone_hash="e" * 64,
                status="pending", expires_at=now + timedelta(minutes=5),
            ))
            with self.assertRaises(IntegrityError):
                db.flush()
            db.rollback()

            first = db.get(CustomerVerificationTransaction, "a" * 64)
            first.status = "superseded"
            db.commit()
            db.add(CustomerVerificationTransaction(
                transaction_id_hash="b" * 64, session_id=session.id,
                business_id=business_a.id, channel="web", phone_hash="e" * 64,
                status="pending", expires_at=now + timedelta(minutes=5),
            ))
            db.commit()

            db.add(CustomerVerificationTransaction(
                transaction_id_hash="c" * 64, session_id=session.id,
                business_id=business_b.id, channel="web", phone_hash="d" * 64,
                status="failed", expires_at=now + timedelta(minutes=5),
            ))
            with self.assertRaises(IntegrityError):
                db.flush()

    def test_create_all_existing_compatible_table_is_validated_without_recreation(self):
        scenario = "create_all"
        with self.engines[scenario].begin() as connection:
            self._verify_connection(connection, self.schemas[scenario])
            Base.metadata.create_all(bind=connection)
        with self._connection(scenario) as connection:
            self._verify_connection(connection, self.schemas[scenario])
            before = _schema_inventory(connection, self.schemas[scenario])
        self._run_alembic(scenario, "upgrade", CURRENT_REVISION)
        self._assert_revision(scenario, CURRENT_REVISION)
        with self._connection(scenario) as connection:
            self._verify_connection(connection, self.schemas[scenario])
            after = _schema_inventory(connection, self.schemas[scenario])
        self.assertEqual(
            {name: data for name, data in after.items() if name != "alembic_version"},
            before,
        )

    def test_incompatible_existing_table_is_rejected_without_schema_changes(self):
        scenario = "incompatible"
        self._prepare_previous_revision(scenario)
        with self.engines[scenario].begin() as connection:
            self._verify_connection(connection, self.schemas[scenario])
            connection.exec_driver_sql(
                "CREATE TABLE customer_verification_transactions (id integer PRIMARY KEY)"
            )
        with self._connection(scenario) as connection:
            self._verify_connection(connection, self.schemas[scenario])
            before = _schema_inventory(connection, self.schemas[scenario])
        with self.assertRaisesRegex(RuntimeError, "incompatible"):
            self._run_alembic(scenario, "upgrade", CURRENT_REVISION)
        self._assert_revision(scenario, PREVIOUS_REVISION)
        with self._connection(scenario) as connection:
            self._verify_connection(connection, self.schemas[scenario])
            after = _schema_inventory(connection, self.schemas[scenario])
        self.assertEqual(after, before)

    def test_downgrade_removes_only_revision_05_objects(self):
        scenario = "downgrade"
        self._prepare_previous_revision(scenario)
        with self._connection(scenario) as connection:
            self._verify_connection(connection, self.schemas[scenario])
            before = _schema_inventory(connection, self.schemas[scenario])
        self._run_alembic(scenario, "upgrade", CURRENT_REVISION)
        self._run_alembic(scenario, "downgrade", PREVIOUS_REVISION)
        self._assert_revision(scenario, PREVIOUS_REVISION)
        with self._connection(scenario) as connection:
            self._verify_connection(connection, self.schemas[scenario])
            after = _schema_inventory(connection, self.schemas[scenario])
        self.assertEqual(after, before)

    def test_downgrade_preserves_preexisting_session_unique_constraint(self):
        scenario = "preexisting_constraint"
        self._prepare_previous_revision(scenario)
        with self.engines[scenario].begin() as connection:
            self._verify_connection(connection, self.schemas[scenario])
            connection.exec_driver_sql(
                "ALTER TABLE conversation_sessions "
                f"ADD CONSTRAINT {SESSION_UNIQUE_CONSTRAINT} "
                "UNIQUE (business_id, id)"
            )

        self._run_alembic(scenario, "upgrade", CURRENT_REVISION)
        self._assert_revision(scenario, CURRENT_REVISION)
        self._run_alembic(scenario, "downgrade", PREVIOUS_REVISION)
        self._assert_revision(scenario, PREVIOUS_REVISION)

        with self._connection(scenario) as connection:
            self._verify_connection(connection, self.schemas[scenario])
            constraints = inspect(connection).get_unique_constraints(
                "conversation_sessions", schema=self.schemas[scenario]
            )
            self.assertIn(
                SESSION_UNIQUE_CONSTRAINT,
                {item.get("name") for item in constraints},
            )
            self.assertNotIn(
                "customer_verification_transactions",
                inspect(connection).get_table_names(schema=self.schemas[scenario]),
            )


if __name__ == "__main__":
    unittest.main()
