"""Opt-in PostgreSQL migration verification for revision 20261210_06.

The test uses a new ``receptiai_it_<uuid>`` schema on ``receptiai_test`` and
leaves the schema in place after the test.
"""

import os
from pathlib import Path
import unittest
from uuid import uuid4

from alembic import command
from alembic.config import Config
import sqlalchemy as sa
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database.base import Base
import app.database.init_db  # noqa: F401 - register every mapped table.
from app.models.business import Business
from app.models.customer import Customer
from app.models.customer_memory import CustomerMemory


BACKEND_ROOT = Path(__file__).resolve().parents[1]
ALEMBIC_CONFIG_PATH = BACKEND_ROOT / "alembic.ini"
PREVIOUS_REVISION = "20261209_05"
CURRENT_REVISION = "20261210_06"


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
            "PostgreSQL migration test connection escaped its verified scope."
        )


class CustomerMemoryPostgreSQLMigrationTests(unittest.TestCase):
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
                    tables=[Business.__table__, Customer.__table__],
                )
        except Exception:
            if cls.engine is not None:
                cls.engine.dispose()
            cls.base_engine.dispose()
            raise

    @classmethod
    def tearDownClass(cls):
        if cls.engine is not None:
            cls.engine.dispose()
        cls.base_engine.dispose()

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
    def _verify_connection(cls, connection, expected_schema):
        database, schema = connection.execute(
            text("SELECT current_database(), current_schema()")
        ).one()
        if database != "receptiai_test" or schema != expected_schema:
            raise RuntimeError(
                "PostgreSQL migration test connection escaped its verified scope."
            )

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
            inspector = inspect(connection)
            tables = set(inspector.get_table_names(schema=self.test_schema))
            self.assertIn("customer_memories", tables)

            columns = {
                column["name"]: column
                for column in inspector.get_columns(
                    "customer_memories",
                    schema=self.test_schema,
                )
            }
            self.assertEqual(
                set(columns),
                {
                    "id",
                    "business_id",
                    "customer_id",
                    "summary",
                    "preferences",
                    "through_sequence_no",
                    "version",
                    "created_at",
                    "updated_at",
                },
            )
            self.assertIsInstance(columns["preferences"]["type"], sa.JSON)
            self.assertTrue(columns["created_at"]["type"].timezone)
            self.assertTrue(columns["updated_at"]["type"].timezone)

            primary_key = inspector.get_pk_constraint(
                "customer_memories",
                schema=self.test_schema,
            )
            self.assertEqual(primary_key["constrained_columns"], ["id"])
            unique_constraints = inspector.get_unique_constraints(
                "customer_memories",
                schema=self.test_schema,
            )
            self.assertIn(
                "uq_customer_memories_business_customer",
                {constraint.get("name") for constraint in unique_constraints},
            )
            foreign_keys = {
                foreign_key.get("name"): foreign_key
                for foreign_key in inspector.get_foreign_keys(
                    "customer_memories",
                    schema=self.test_schema,
                )
            }
            self.assertEqual(
                set(foreign_keys),
                {
                    "fk_customer_memories_business",
                    "fk_customer_memories_customer",
                    "fk_customer_memories_business_customer",
                },
            )
            composite_fk = foreign_keys[
                "fk_customer_memories_business_customer"
            ]
            self.assertEqual(
                composite_fk["constrained_columns"],
                ["business_id", "customer_id"],
            )
            self.assertEqual(composite_fk["referred_table"], "customers")
            self.assertEqual(
                composite_fk["referred_columns"],
                ["business_id", "id"],
            )
            checks = inspector.get_check_constraints(
                "customer_memories",
                schema=self.test_schema,
            )
            self.assertEqual(
                {constraint.get("name") for constraint in checks},
                {
                    "ck_customer_memories_sequence_nonnegative",
                    "ck_customer_memories_version_positive",
                },
            )
            indexes = inspector.get_indexes(
                "customer_memories",
                schema=self.test_schema,
            )
            self.assertIn(
                (
                    "ix_customer_memories_business_updated",
                    ("business_id", "updated_at"),
                ),
                {
                    (
                        index.get("name"),
                        tuple(index.get("column_names") or ()),
                    )
                    for index in indexes
                },
            )

        with Session(self.engine) as db:
            suffix = uuid4().hex
            business_a = Business(
                slug=f"memory-a-{suffix}",
                name="Memory A",
                industry="Testing",
                phone=f"1{suffix[:9]}",
                email=f"a-{suffix}@example.test",
            )
            business_b = Business(
                slug=f"memory-b-{suffix}",
                name="Memory B",
                industry="Testing",
                phone=f"2{suffix[:9]}",
                email=f"b-{suffix}@example.test",
            )
            db.add_all([business_a, business_b])
            db.flush()
            customer = Customer(
                business_id=business_a.id,
                name="Memory customer",
                phone=f"3{suffix[:9]}",
            )
            db.add(customer)
            db.flush()

            memory = CustomerMemory(
                business_id=business_a.id,
                customer_id=customer.id,
                summary="Prefers email.",
                preferences={"contact": "email"},
                through_sequence_no=1,
                version=1,
            )
            db.add(memory)
            db.commit()
            db.refresh(memory)
            self.assertEqual(memory.preferences, {"contact": "email"})

            with self.assertRaises(IntegrityError):
                with db.begin_nested():
                    db.add(
                        CustomerMemory(
                            business_id=business_a.id,
                            customer_id=customer.id,
                            preferences={},
                            through_sequence_no=2,
                            version=1,
                        )
                    )
                    db.flush()

            with self.assertRaises(IntegrityError):
                with db.begin_nested():
                    db.add(
                        CustomerMemory(
                            business_id=business_b.id,
                            customer_id=customer.id,
                            preferences={},
                            through_sequence_no=1,
                            version=1,
                        )
                    )
                    db.flush()

            with self.assertRaises(IntegrityError):
                with db.begin_nested():
                    db.add(
                        CustomerMemory(
                            business_id=business_a.id,
                            customer_id=customer.id,
                            preferences={},
                            through_sequence_no=-1,
                            version=1,
                        )
                    )
                    db.flush()

        self._run_alembic("downgrade", PREVIOUS_REVISION)
        self._assert_revision(PREVIOUS_REVISION)
        with self.engine.connect() as connection:
            tables = set(
                inspect(connection).get_table_names(schema=self.test_schema)
            )
            self.assertNotIn("customer_memories", tables)
            self.assertIn("businesses", tables)
            self.assertIn("customers", tables)


if __name__ == "__main__":
    unittest.main()
