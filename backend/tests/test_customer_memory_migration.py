import importlib.util
from pathlib import Path
import unittest

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.business import Business
from app.models.customer import Customer
from app.models.customer_memory import CustomerMemory


MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "versions"
    / "20261210_06_customer_memories.py"
)
SPEC = importlib.util.spec_from_file_location(
    "customer_memory_migration", MIGRATION_PATH
)
MIGRATION = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MIGRATION)


class CustomerMemoryMigrationTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite+pysqlite:///:memory:")

        @event.listens_for(self.engine, "connect")
        def enable_foreign_keys(connection, _record):
            cursor = connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        with self.engine.begin() as connection:
            connection.execute(
                text("CREATE TABLE businesses (id INTEGER PRIMARY KEY)")
            )
            connection.execute(
                text(
                    "CREATE TABLE customers ("
                    "id INTEGER PRIMARY KEY, business_id INTEGER NOT NULL, "
                    "UNIQUE (business_id, id), "
                    "FOREIGN KEY (business_id) REFERENCES businesses(id))"
                )
            )

    def tearDown(self):
        self.engine.dispose()

    def _run_migration(self, operation):
        with self.engine.begin() as connection:
            context = MigrationContext.configure(connection)
            with Operations.context(context):
                operation()

    def test_upgrade_creates_tenant_constraints_indexes_and_downgrade(self):
        self._run_migration(MIGRATION.upgrade)
        inspector = inspect(self.engine)
        self.assertIn("customer_memories", inspector.get_table_names())
        self.assertIn(
            MIGRATION.UNIQUE_NAME,
            {
                item.get("name")
                for item in inspector.get_unique_constraints("customer_memories")
            },
        )
        self.assertIn(
            MIGRATION.COMPOSITE_FK_NAME,
            {
                item.get("name")
                for item in inspector.get_foreign_keys("customer_memories")
            },
        )
        self.assertIn(
            MIGRATION.INDEX_NAME,
            {
                item.get("name")
                for item in inspector.get_indexes("customer_memories")
            },
        )

        with self.engine.begin() as connection:
            connection.execute(text("INSERT INTO businesses VALUES (1), (2)"))
            connection.execute(
                text("INSERT INTO customers (id, business_id) VALUES (10, 1)")
            )
            connection.execute(
                text(
                    "INSERT INTO customer_memories "
                    "(business_id, customer_id, summary) VALUES (1, 10, 'Useful note')"
                )
            )
            with self.assertRaises(IntegrityError):
                with connection.begin_nested():
                    connection.execute(
                        text(
                            "INSERT INTO customer_memories "
                            "(business_id, customer_id, summary) "
                            "VALUES (2, 10, 'Cross-tenant note')"
                        )
                    )

        self._run_migration(MIGRATION.downgrade)
        self.assertNotIn("customer_memories", inspect(self.engine).get_table_names())

    def test_create_all_table_is_rejected_without_modification(self):
        import app.database.init_db  # noqa: F401 - register every mapped table.
        from app.database.base import Base

        bootstrap_engine = create_engine("sqlite+pysqlite:///:memory:")

        def schema_snapshot():
            inspector = inspect(bootstrap_engine)
            return {
                "columns": tuple(
                    (
                        column["name"],
                        str(column["type"]),
                        column["nullable"],
                        str(column.get("default")),
                    )
                    for column in inspector.get_columns("customer_memories")
                ),
                "primary_key": tuple(
                    inspector.get_pk_constraint("customer_memories").get(
                        "constrained_columns",
                        (),
                    )
                ),
                "unique_constraints": tuple(sorted(
                    (
                        constraint.get("name"),
                        tuple(constraint.get("column_names") or ()),
                    )
                    for constraint in inspector.get_unique_constraints(
                        "customer_memories"
                    )
                )),
                "foreign_keys": tuple(sorted(
                    (
                        foreign_key.get("name"),
                        tuple(foreign_key.get("constrained_columns") or ()),
                        foreign_key.get("referred_table"),
                        tuple(foreign_key.get("referred_columns") or ()),
                    )
                    for foreign_key in inspector.get_foreign_keys(
                        "customer_memories"
                    )
                )),
                "checks": tuple(sorted(
                    (
                        constraint.get("name"),
                        " ".join((constraint.get("sqltext") or "").split()),
                    )
                    for constraint in inspector.get_check_constraints(
                        "customer_memories"
                    )
                )),
                "indexes": tuple(sorted(
                    (
                        index.get("name"),
                        tuple(index.get("column_names") or ()),
                        index.get("unique"),
                    )
                    for index in inspector.get_indexes("customer_memories")
                )),
            }

        try:
            with bootstrap_engine.begin() as connection:
                Base.metadata.create_all(bind=connection)
            with Session(bootstrap_engine) as db:
                business = Business(
                    slug="preexisting-memory-business",
                    name="Preexisting business",
                    industry="Testing",
                    phone="111",
                    email="preexisting@example.test",
                )
                db.add(business)
                db.flush()
                customer = Customer(
                    business_id=business.id,
                    name="Preexisting customer",
                    phone="100",
                )
                db.add(customer)
                db.flush()
                db.add(
                    CustomerMemory(
                        business_id=business.id,
                        customer_id=customer.id,
                        summary="Keep this row.",
                        preferences={"contact": "email"},
                        through_sequence_no=1,
                        version=1,
                    )
                )
                db.commit()

            before = schema_snapshot()
            with self.assertRaisesRegex(RuntimeError, "refuses to adopt"):
                with bootstrap_engine.begin() as connection:
                    context = MigrationContext.configure(connection)
                    with Operations.context(context):
                        MIGRATION.upgrade()

            self.assertEqual(schema_snapshot(), before)
            self.assertIn(
                "customer_memories",
                inspect(bootstrap_engine).get_table_names(),
            )
            with bootstrap_engine.connect() as connection:
                stored = connection.execute(
                    text(
                        "SELECT summary FROM customer_memories "
                        "WHERE summary = 'Keep this row.'"
                    )
                ).scalar_one()
            self.assertEqual(stored, "Keep this row.")
        finally:
            bootstrap_engine.dispose()

    def test_incompatible_preexisting_table_is_rejected(self):
        with self.engine.begin() as connection:
            connection.execute(
                text("CREATE TABLE customer_memories (id INTEGER PRIMARY KEY)")
            )
        with self.assertRaisesRegex(RuntimeError, "refuses to adopt"):
            self._run_migration(MIGRATION.upgrade)
        self.assertEqual(
            {
                column["name"]
                for column in inspect(self.engine).get_columns("customer_memories")
            },
            {"id"},
        )


if __name__ == "__main__":
    unittest.main()
