import hashlib
import unittest

from sqlalchemy import create_engine, event
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.business import Business
from app.models.conversation_message import ConversationMessage
from app.models.conversation_session import ConversationSession
from app.models.conversation_summary import ConversationSummary
from app.models.conversation_tool_operation import ConversationToolOperation
from app.models.conversation_turn import ConversationTurn
from app.models.customer import Customer


class ConversationModelTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite+pysqlite:///:memory:")

        @event.listens_for(self.engine, "connect")
        def enable_foreign_keys(connection, _record):
            cursor = connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        Business.metadata.create_all(
            self.engine,
            tables=[
                Business.__table__,
                Customer.__table__,
                ConversationSession.__table__,
                ConversationMessage.__table__,
                ConversationSummary.__table__,
                ConversationTurn.__table__,
                ConversationToolOperation.__table__,
            ],
        )
        with Session(self.engine) as db:
            db.add_all(
                [
                    Business(
                        id=1,
                        slug="clinic-one",
                        public_slug="clinic-one",
                        name="Clinic One",
                        industry="Health",
                        phone="111",
                        email="one@example.com",
                    ),
                    Business(
                        id=2,
                        slug="clinic-two",
                        public_slug="clinic-two",
                        name="Clinic Two",
                        industry="Health",
                        phone="222",
                        email="two@example.com",
                    ),
                    Customer(
                        id=11,
                        business_id=1,
                        name="One Customer",
                        phone="100",
                    ),
                    Customer(
                        id=22,
                        business_id=2,
                        name="Two Customer",
                        phone="200",
                    ),
                ]
            )
            db.commit()

    def tearDown(self):
        self.engine.dispose()

    def test_anonymous_session_and_same_business_customer_attachment(self):
        with Session(self.engine) as db:
            session = ConversationSession(business_id=1, customer_id=None)
            db.add(session)
            db.commit()
            self.assertIsNotNone(session.id)
            self.assertEqual(session.channel, "web")
            self.assertEqual(session.status, "active")
            self.assertIsNone(session.customer_id)

            session.customer_id = 11
            db.commit()
            self.assertEqual(session.customer_id, 11)

    def test_database_rejects_cross_business_customer_attachment(self):
        with Session(self.engine) as db:
            session = ConversationSession(business_id=1, customer_id=None)
            db.add(session)
            db.commit()
            session.customer_id = 22
            with self.assertRaises(IntegrityError):
                db.commit()

    def test_access_credential_is_stored_as_hash(self):
        raw_credential = "a" * 43  # 32 random bytes encoded as unpadded URL-safe base64.
        credential_hash = hashlib.sha256(raw_credential.encode("ascii")).hexdigest()
        with Session(self.engine) as db:
            session = ConversationSession(
                business_id=1,
                access_token_hash=credential_hash,
                active_identity_hash="b" * 64,
                channel_identity_hash="c" * 64,
            )
            db.add(session)
            db.commit()
            db.refresh(session)
            self.assertEqual(session.access_token_hash, credential_hash)
            self.assertNotIn(raw_credential, repr(session))

    def test_closed_session_must_not_retain_resume_credentials(self):
        with Session(self.engine) as db:
            db.add(
                ConversationSession(
                    business_id=1,
                    status="closed",
                    access_token_hash="a" * 64,
                    active_identity_hash="b" * 64,
                )
            )
            with self.assertRaises(IntegrityError):
                db.commit()

    def test_duplicate_sequence_and_idempotency_are_rejected_per_session(self):
        with Session(self.engine) as db:
            session = ConversationSession(business_id=1)
            db.add(session)
            db.flush()
            db.add_all(
                [
                    ConversationMessage(
                        session_id=session.id,
                        sender="user",
                        message="first",
                        sequence_no=1,
                        idempotency_key="request-1",
                    ),
                    ConversationMessage(
                        session_id=session.id,
                        sender="user",
                        message="duplicate sequence",
                        sequence_no=1,
                        idempotency_key="request-2",
                    ),
                ]
            )
            with self.assertRaises(IntegrityError):
                db.commit()

            db.rollback()
            session = ConversationSession(business_id=1)
            db.add(session)
            db.flush()
            db.add(
                ConversationMessage(
                    session_id=session.id,
                    sender="user",
                    message="first",
                    sequence_no=1,
                    idempotency_key="same-key",
                )
            )
            db.commit()

            other_session = ConversationSession(business_id=1)
            db.add(other_session)
            db.flush()
            db.add(
                ConversationMessage(
                    session_id=other_session.id,
                    sender="user",
                    message="same key in another session",
                    sequence_no=1,
                    idempotency_key="same-key",
                )
            )
            db.commit()
            db.rollback()

            db.add_all(
                [
                    ConversationMessage(
                        session_id=session.id,
                        sender="user",
                        message="second",
                        sequence_no=2,
                        idempotency_key="same-key",
                    ),
                ]
            )
            with self.assertRaises(IntegrityError):
                db.commit()

    def test_structured_tool_events_and_summary_watermark_round_trip(self):
        tool_calls = [{"id": "call-1", "name": "lookup", "args": {"q": "hours"}}]
        tool_result = {"ok": True, "result": {"open": True}}
        with Session(self.engine) as db:
            session = ConversationSession(business_id=1)
            db.add(session)
            db.flush()
            db.add_all(
                [
                    ConversationMessage(
                        session_id=session.id,
                        sender="assistant",
                        message="",
                        sequence_no=1,
                        event_type="tool_call",
                        tool_calls=tool_calls,
                        tool_call_id="call-1",
                        tool_name="lookup",
                        turn_id="turn-1",
                    ),
                    ConversationMessage(
                        session_id=session.id,
                        sender="tool",
                        message="{\"open\":true}",
                        sequence_no=2,
                        event_type="tool_result",
                        event_data=tool_result,
                        tool_call_id="call-1",
                        tool_name="lookup",
                        turn_id="turn-1",
                    ),
                    ConversationSummary(
                        session_id=session.id,
                        summary="Business hours were discussed.",
                    ),
                    ConversationSummary(
                        session_id=session.id,
                        summary="Business hours were discussed.",
                        through_sequence_no=2,
                    ),
                ]
            )
            db.commit()

            messages = (
                db.query(ConversationMessage)
                .filter_by(session_id=session.id)
                .order_by(ConversationMessage.sequence_no)
                .all()
            )
            summaries = (
                db.query(ConversationSummary)
                .filter_by(session_id=session.id)
                .order_by(ConversationSummary.id)
                .all()
            )
            self.assertEqual(messages[0].tool_calls, tool_calls)
            self.assertEqual(messages[1].event_data, tool_result)
            self.assertEqual(messages[1].tool_call_id, "call-1")
            self.assertIsNone(summaries[0].through_sequence_no)
            self.assertEqual(summaries[1].through_sequence_no, 2)


if __name__ == "__main__":
    unittest.main()
