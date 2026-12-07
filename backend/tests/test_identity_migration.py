import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import URL


BACKEND_ROOT = Path(__file__).resolve().parents[1]


def create_legacy_database(database_path: Path, *, mismatched_session: bool = False) -> None:
    engine = create_engine(URL.create("sqlite", database=str(database_path)))
    with engine.begin() as connection:
        connection.execute(
            text(
                """
                CREATE TABLE businesses (
                    id INTEGER PRIMARY KEY,
                    name VARCHAR(255) NOT NULL,
                    industry VARCHAR(100) NOT NULL,
                    phone VARCHAR(20) NOT NULL,
                    email VARCHAR(255) NOT NULL,
                    address VARCHAR(500),
                    verification_status VARCHAR(50) NOT NULL DEFAULT 'PENDING',
                    created_at DATETIME,
                    updated_at DATETIME
                )
                """
            )
        )
        connection.execute(
            text(
                "INSERT INTO businesses (id, name, industry, phone, email) "
                "VALUES (1, 'North Shore Clinic', 'Health', '111', 'one@example.com'), "
                "(2, 'North Shore Clinic', 'Health', '222', 'two@example.com')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO businesses "
                "(id, name, industry, phone, email, verification_status) "
                "VALUES (3, 'Verified Clinic', 'Health', '333', "
                "'three@example.com', 'VERIFIED')"
            )
        )
        connection.execute(
            text(
                """
                CREATE TABLE customers (
                    id INTEGER PRIMARY KEY,
                    business_id INTEGER NOT NULL,
                    name VARCHAR(255) NOT NULL,
                    phone VARCHAR(20) NOT NULL,
                    email VARCHAR(255),
                    created_at DATETIME,
                    FOREIGN KEY (business_id) REFERENCES businesses(id)
                )
                """
            )
        )
        connection.execute(
            text(
                "INSERT INTO customers (id, business_id, name, phone) "
                "VALUES (31, 1, 'Legacy Customer', '100'), "
                "(32, 3, 'Verified Customer', '300')"
            )
        )
        connection.execute(
            text(
                """
                CREATE TABLE conversation_sessions (
                    id INTEGER PRIMARY KEY,
                    business_id INTEGER NOT NULL,
                    customer_id INTEGER NOT NULL,
                    started_at DATETIME,
                    ended_at DATETIME,
                    FOREIGN KEY (business_id) REFERENCES businesses(id),
                    FOREIGN KEY (customer_id) REFERENCES customers(id)
                )
                """
            )
        )
        session_business_id = 3 if mismatched_session else 1
        customer_id = 31 if mismatched_session else 31
        connection.execute(
            text(
                "INSERT INTO conversation_sessions "
                "(id, business_id, customer_id, started_at, ended_at) "
                "VALUES (101, :business_id, :customer_id, '2026-01-01 09:00:00', NULL), "
                "(102, 1, 31, '2026-01-01 10:00:00', '2026-01-01 11:00:00'), "
                "(103, 1, 31, '2026-01-02 08:00:00.123456', NULL), "
                "(104, 1, 31, NULL, NULL)"
            ),
            {"business_id": session_business_id, "customer_id": customer_id},
        )
        connection.execute(
            text(
                """
                CREATE TABLE conversation_messages (
                    id INTEGER PRIMARY KEY,
                    session_id INTEGER NOT NULL,
                    sender VARCHAR(50) NOT NULL,
                    message TEXT NOT NULL,
                    created_at DATETIME,
                    FOREIGN KEY (session_id) REFERENCES conversation_sessions(id)
                )
                """
            )
        )
        connection.execute(
            text(
                "INSERT INTO conversation_messages "
                "(id, session_id, sender, message, created_at) VALUES "
                "(11, 101, 'user', 'Hi', '2026-01-01 09:01:00'), "
                "(12, 101, 'assistant', 'Hello', '2026-01-01 09:01:00'), "
                "(13, 101, 'legacy-tool', 'old event', '2026-01-01 09:02:00'), "
                "(14, 102, 'user', 'Bye', '2026-01-01 10:01:00')"
            )
        )
        connection.execute(
            text(
                """
                CREATE TABLE conversation_summaries (
                    id INTEGER PRIMARY KEY,
                    session_id INTEGER NOT NULL,
                    summary TEXT NOT NULL,
                    created_at DATETIME,
                    FOREIGN KEY (session_id) REFERENCES conversation_sessions(id)
                )
                """
            )
        )
        connection.execute(
            text(
                "INSERT INTO conversation_summaries (id, session_id, summary) "
                "VALUES (51, 101, 'Legacy summary')"
            )
        )
    engine.dispose()


class BusinessIdentityMigrationTests(unittest.TestCase):
    def test_existing_businesses_receive_stable_unique_slugs(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "migration.db"
            engine = create_engine(
                URL.create("sqlite", database=str(database_path))
            )
            engine.dispose()
            create_legacy_database(database_path)
            engine = create_engine(URL.create("sqlite", database=str(database_path)))

            env = os.environ.copy()
            env["DATABASE_URL"] = str(
                URL.create("sqlite", database=str(database_path))
            )
            env["PYTHONPATH"] = str(BACKEND_ROOT)
            result = subprocess.run(
                [sys.executable, "-m", "alembic", "upgrade", "head"],
                cwd=BACKEND_ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

            inspector = inspect(engine)
            business_columns = {
                item["name"]: item for item in inspector.get_columns("businesses")
            }
            self.assertFalse(business_columns["slug"]["nullable"])
            self.assertTrue(business_columns["public_slug"]["nullable"])
            self.assertIn("users", inspector.get_table_names())
            self.assertIn("business_memberships", inspector.get_table_names())
            self.assertTrue(
                any(
                    index["name"] == "uq_businesses_slug" and index["unique"]
                    for index in inspector.get_indexes("businesses")
                )
            )
            self.assertTrue(
                any(
                    index["name"] == "uq_businesses_public_slug" and index["unique"]
                    for index in inspector.get_indexes("businesses")
                )
            )
            with engine.connect() as connection:
                rows = [
                    tuple(row)
                    for row in connection.execute(
                        text(
                            "SELECT slug, public_slug FROM businesses ORDER BY id"
                        )
                    ).all()
                ]
            self.assertEqual(
                rows,
                [
                    ("north-shore-clinic-1", None),
                    ("north-shore-clinic-2", None),
                    ("verified-clinic-3", "verified-clinic-3"),
                ],
            )

            with engine.connect() as connection:
                sessions = [
                    tuple(row)
                    for row in connection.execute(
                        text(
                            "SELECT id, business_id, customer_id, channel, status, "
                            "access_token_hash, channel_identity_hash, active_identity_hash "
                            "FROM conversation_sessions ORDER BY id"
                        )
                    ).all()
                ]
                activity = dict(
                    connection.execute(
                        text(
                            "SELECT id, last_activity_at "
                            "FROM conversation_sessions ORDER BY id"
                        )
                    ).all()
                )
                messages = [
                    tuple(row)
                    for row in connection.execute(
                        text(
                            "SELECT id, session_id, sender, sequence_no, event_type, "
                            "idempotency_key, provider_message_id "
                            "FROM conversation_messages ORDER BY id"
                        )
                    ).all()
                ]
                summary = connection.execute(
                    text(
                        "SELECT id, session_id, summary, through_sequence_no "
                        "FROM conversation_summaries WHERE id = 51"
                    )
                ).one()
            engine.dispose()
            self.assertEqual(sessions[0][:6], (101, 1, 31, "web", "active", None))
            self.assertIsNotNone(sessions[0][6])
            self.assertIsNone(sessions[0][7])
            self.assertEqual(sessions[1][:6], (102, 1, 31, "web", "closed", None))
            self.assertEqual(
                datetime.fromisoformat(activity[101]),
                datetime(2026, 1, 1, 9, 2),
            )
            self.assertEqual(
                datetime.fromisoformat(activity[103]),
                datetime(2026, 1, 2, 8, 0, 0, 123456),
            )
            self.assertIsNone(datetime.fromisoformat(activity[101]).tzinfo)
            self.assertIsNotNone(activity[104])
            self.assertEqual(
                messages,
                [
                    (11, 101, "user", 1, "user_message", None, None),
                    (12, 101, "assistant", 2, "assistant_message", None, None),
                    (13, 101, "legacy-tool", 3, "legacy_message", None, None),
                    (14, 102, "user", 1, "user_message", None, None),
                ],
            )
            self.assertEqual(tuple(summary), (51, 101, "Legacy summary", None))

    def test_migration_stops_on_legacy_customer_business_mismatch(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "mismatch.db"
            create_legacy_database(database_path, mismatched_session=True)
            env = os.environ.copy()
            env["DATABASE_URL"] = str(
                URL.create("sqlite", database=str(database_path))
            )
            env["PYTHONPATH"] = str(BACKEND_ROOT)
            result = subprocess.run(
                [sys.executable, "-m", "alembic", "upgrade", "head"],
                cwd=BACKEND_ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("mismatched legacy session(s)", result.stdout + result.stderr)
            self.assertIn("session_id=101", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
