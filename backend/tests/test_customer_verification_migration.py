import importlib.util
from pathlib import Path
import unittest

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text


MIGRATION_PATH = Path(__file__).resolve().parents[1] / "migrations" / "versions" / "20261208_04_customer_verification.py"
SPEC = importlib.util.spec_from_file_location("customer_verification_migration", MIGRATION_PATH)
MIGRATION = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MIGRATION)


class CustomerVerificationMigrationTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite+pysqlite:///:memory:")
        with self.engine.begin() as connection:
            connection.execute(text("CREATE TABLE businesses (id INTEGER PRIMARY KEY)"))
            connection.execute(text("CREATE TABLE customers (id INTEGER PRIMARY KEY, business_id INTEGER NOT NULL, phone VARCHAR(20) NOT NULL)"))
            connection.execute(text("CREATE TABLE conversation_sessions (id INTEGER PRIMARY KEY, business_id INTEGER NOT NULL, customer_id INTEGER)"))

    def tearDown(self):
        self.engine.dispose()

    def migrate(self):
        with self.engine.begin() as connection:
            context = MigrationContext.configure(connection)
            with Operations.context(context):
                MIGRATION.upgrade()

    def downgrade(self):
        with self.engine.begin() as connection:
            context = MigrationContext.configure(connection)
            with Operations.context(context):
                MIGRATION.downgrade()

    def test_adds_nullable_verification_fields_and_indexed_challenge_table(self):
        with self.engine.begin() as connection:
            connection.execute(text("INSERT INTO businesses VALUES (1)"))
            connection.execute(text("INSERT INTO customers VALUES (1, 1, '+15551234567')"))
            connection.execute(text("INSERT INTO conversation_sessions VALUES (1, 1, 1)"))
        self.migrate()
        inspector = inspect(self.engine)
        columns = {column["name"]: column for column in inspector.get_columns("conversation_sessions")}
        self.assertTrue(columns["customer_verified_at"]["nullable"])
        self.assertTrue(columns["verified_phone_hash"]["nullable"])
        self.assertIn("customer_verification_challenges", inspector.get_table_names())
        self.assertIn("customer_verification_rate_limits", inspector.get_table_names())
        self.assertTrue(any(index["name"] == "uq_customers_business_phone" and index["unique"] for index in inspector.get_indexes("customers")))
        with self.engine.connect() as connection:
            self.assertEqual(connection.scalar(text("SELECT COUNT(*) FROM customers")), 1)
            self.assertEqual(connection.scalar(text("SELECT COUNT(*) FROM conversation_sessions")), 1)
        self.downgrade()
        inspector = inspect(self.engine)
        remaining_columns = {column["name"] for column in inspector.get_columns("conversation_sessions")}
        self.assertNotIn("customer_verified_at", remaining_columns)
        self.assertNotIn("verified_phone_hash", remaining_columns)
        self.assertNotIn("customer_verification_challenges", inspector.get_table_names())
        self.assertNotIn("customer_verification_rate_limits", inspector.get_table_names())
        self.assertNotIn("uq_customers_business_phone", {index["name"] for index in inspector.get_indexes("customers")})
        with self.engine.connect() as connection:
            self.assertEqual(connection.scalar(text("SELECT COUNT(*) FROM customers")), 1)
            self.assertEqual(connection.scalar(text("SELECT COUNT(*) FROM conversation_sessions")), 1)

    def test_duplicate_business_phone_stops_migration_without_merging(self):
        with self.engine.begin() as connection:
            connection.execute(text("INSERT INTO businesses VALUES (1)"))
            connection.execute(text("INSERT INTO customers VALUES (1, 1, '+15551234567'), (2, 1, '+15551234567')"))
        with self.assertRaises(RuntimeError) as raised:
            self.migrate()
        diagnostic = str(raised.exception)
        self.assertIn("business_id=1", diagnostic)
        self.assertIn("phone='+15551234567'", diagnostic)
        self.assertIn("customer_ids=[1, 2]", diagnostic)
        self.assertNotIn("customer_verification_challenges", inspect(self.engine).get_table_names())
        self.assertNotIn("customer_verification_rate_limits", inspect(self.engine).get_table_names())
        self.assertNotIn("customer_verified_at", {column["name"] for column in inspect(self.engine).get_columns("conversation_sessions")})
        self.assertNotIn("uq_customers_business_phone", {index["name"] for index in inspect(self.engine).get_indexes("customers")})
        with self.engine.connect() as connection:
            self.assertEqual(connection.scalar(text("SELECT COUNT(*) FROM customers")), 2)


if __name__ == "__main__":
    unittest.main()
