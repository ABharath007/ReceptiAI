import unittest

from fastapi import HTTPException
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import Session

from app.database.base import Base
from app.models.business import Business
from app.models.customer import Customer
from app.models.customer_memory import CustomerMemory
from app.models.conversation_session import ConversationSession
from app.models.conversation_summary import ConversationSummary
from app.services.customer_memory_service import (
    get_customer_memory,
    upsert_customer_memory,
)


class CustomerMemoryServiceTests(unittest.TestCase):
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
                ConversationSummary.__table__,
                CustomerMemory.__table__,
            ],
        )
        with Session(self.engine) as db:
            db.add_all(
                [
                    Business(
                        id=1,
                        slug="memory-one",
                        name="Memory One",
                        industry="Testing",
                        phone="111",
                        email="one@example.test",
                    ),
                    Business(
                        id=2,
                        slug="memory-two",
                        name="Memory Two",
                        industry="Testing",
                        phone="222",
                        email="two@example.test",
                    ),
                    Customer(id=11, business_id=1, name="Customer One", phone="100"),
                    Customer(id=22, business_id=2, name="Customer Two", phone="100"),
                ]
            )
            db.commit()

    def tearDown(self):
        self.engine.dispose()

    def test_upsert_keeps_one_business_customer_record_and_rejects_stale_sequences(self):
        with Session(self.engine) as db:
            first = upsert_customer_memory(
                db,
                business_id=1,
                customer_id=11,
                summary="Prefers morning appointments.",
                preferences={"appointment_time": "morning"},
                through_sequence_no=4,
            )
            self.assertEqual(first.version, 1)

            updated = upsert_customer_memory(
                db,
                business_id=1,
                customer_id=11,
                summary="Prefers weekday mornings.",
                preferences={"appointment_time": "weekday morning"},
                through_sequence_no=7,
                expected_version=1,
            )
            stale = upsert_customer_memory(
                db,
                business_id=1,
                customer_id=11,
                summary="Stale preference.",
                preferences={},
                through_sequence_no=6,
                expected_version=2,
            )
            count = db.scalar(
                select(func.count()).select_from(CustomerMemory).where(
                    CustomerMemory.business_id == 1,
                    CustomerMemory.customer_id == 11,
                )
            )

            self.assertEqual(count, 1)
            self.assertEqual(updated.id, first.id)
            self.assertEqual(updated.version, 2)
            self.assertEqual(stale.summary, "Prefers weekday mornings.")
            self.assertEqual(stale.through_sequence_no, 7)

    def test_empty_memory_does_not_create_a_record(self):
        with Session(self.engine) as db:
            result = upsert_customer_memory(
                db,
                business_id=1,
                customer_id=11,
                summary="  ",
                preferences={},
                through_sequence_no=1,
            )
            count = db.scalar(select(func.count()).select_from(CustomerMemory))

        self.assertIsNone(result)
        self.assertEqual(count, 0)

    def test_memory_lookup_is_scoped_to_business_and_customer(self):
        with Session(self.engine) as db:
            upsert_customer_memory(
                db,
                business_id=1,
                customer_id=11,
                summary="Prefers morning appointments.",
                preferences={},
                through_sequence_no=1,
            )

            self.assertIsNotNone(
                get_customer_memory(db, business_id=1, customer_id=11)
            )
            self.assertIsNone(
                get_customer_memory(db, business_id=2, customer_id=11)
            )
            self.assertIsNone(
                get_customer_memory(db, business_id=1, customer_id=22)
            )

    def test_same_phone_in_two_businesses_has_independent_memory_and_summaries(self):
        with Session(self.engine) as db:
            session = ConversationSession(
                business_id=1,
                customer_id=11,
                channel="website",
                status="active",
            )
            db.add(session)
            db.flush()
            db.add(
                ConversationSummary(
                    session_id=session.id,
                    summary="Session-level summary.",
                )
            )
            first = upsert_customer_memory(
                db,
                business_id=1,
                customer_id=11,
                summary="First business preference.",
                preferences={},
                through_sequence_no=1,
            )
            second = upsert_customer_memory(
                db,
                business_id=2,
                customer_id=22,
                summary="Second business preference.",
                preferences={},
                through_sequence_no=1,
            )
            session_summary = db.scalar(
                select(ConversationSummary).where(
                    ConversationSummary.session_id == session.id
                )
            )

            self.assertNotEqual(first.id, second.id)
            self.assertEqual(first.summary, "First business preference.")
            self.assertEqual(second.summary, "Second business preference.")
            self.assertEqual(session_summary.summary, "Session-level summary.")

    def test_expected_version_conflict_does_not_overwrite_newer_memory(self):
        with Session(self.engine) as db:
            upsert_customer_memory(
                db,
                business_id=1,
                customer_id=11,
                summary="Current memory.",
                preferences={},
                through_sequence_no=2,
            )
            with self.assertRaises(HTTPException) as raised:
                upsert_customer_memory(
                    db,
                    business_id=1,
                    customer_id=11,
                    summary="Stale overwrite.",
                    preferences={},
                    through_sequence_no=3,
                    expected_version=0,
                )
            self.assertEqual(raised.exception.status_code, 409)
            self.assertEqual(
                get_customer_memory(db, business_id=1, customer_id=11).summary,
                "Current memory.",
            )

    def test_customer_must_belong_to_requested_business(self):
        with Session(self.engine) as db:
            with self.assertRaises(HTTPException) as raised:
                upsert_customer_memory(
                    db,
                    business_id=1,
                    customer_id=22,
                    summary="Must not cross tenants.",
                    preferences={},
                    through_sequence_no=1,
                )
            self.assertEqual(raised.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main()
