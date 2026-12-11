"""Opt-in PostgreSQL multi-worker tests for durable conversation turns."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import threading
import time
import unittest
from types import SimpleNamespace
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import HTTPException
from langchain_core.messages import AIMessage, ToolMessage
from sqlalchemy import create_engine, func, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker
from unittest.mock import patch

from app.ai.context import AgentContext
from app.ai.context_manager import get_context, reset_context, set_context
from app.database.base import Base
from app.models.business import Business
from app.models.conversation_message import ConversationMessage
from app.models.conversation_session import ConversationSession
from app.models.conversation_tool_operation import ConversationToolOperation
from app.models.conversation_turn import ConversationTurn
from app.models.customer import Customer
from app.services import conversation_tool_operation_service
from app.services.conversation_service import create_conversation_session
from app.services.conversation_tool_operation_service import (
    persist_tool_call_batch,
    recover_pending_tool_operations,
    wrap_tool_call,
)
from app.services.conversation_turn_service import (
    claim_conversation_turn,
    heartbeat_conversation_turn,
    mark_conversation_turn_execution_started,
)


_MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "versions"
    / "20261211_09_tool_operation_commit_fence.py"
)
_MIGRATION_SPEC = importlib.util.spec_from_file_location(
    "conversation_tool_operation_commit_fence_migration",
    _MIGRATION_PATH,
)
_COMMIT_FENCE_MIGRATION = importlib.util.module_from_spec(_MIGRATION_SPEC)
_MIGRATION_SPEC.loader.exec_module(_COMMIT_FENCE_MIGRATION)


class ConversationTurnClaimPostgreSQLTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raw_url = os.getenv("RECEPTIAI_POSTGRES_TEST_URL")
        if not raw_url:
            raise unittest.SkipTest(
                "Set RECEPTIAI_POSTGRES_TEST_URL to run PostgreSQL turn-claim tests."
            )
        try:
            url = make_url(raw_url)
        except Exception:
            raise RuntimeError(
                "RECEPTIAI_POSTGRES_TEST_URL is not a valid SQLAlchemy URL."
            ) from None
        if url.get_backend_name() != "postgresql" or url.database != "receptiai_test":
            raise RuntimeError(
                "PostgreSQL turn-claim tests may connect only to receptiai_test."
            )

        cls.base_engine = create_engine(url, pool_size=5, max_overflow=5)
        try:
            with cls.base_engine.begin() as connection:
                database_name = connection.execute(
                    text("SELECT current_database()")
                ).scalar_one()
                if database_name != "receptiai_test":
                    raise RuntimeError(
                        "PostgreSQL server connected to an unexpected database."
                    )
                cls.test_schema = f"receptiai_it_{uuid4().hex}"
                schema_exists = connection.execute(
                    text(
                        "SELECT EXISTS (SELECT 1 FROM information_schema.schemata "
                        "WHERE schema_name = :schema_name)"
                    ),
                    {"schema_name": cls.test_schema},
                ).scalar_one()
                if schema_exists:
                    raise RuntimeError("Generated PostgreSQL test schema already exists.")
                connection.exec_driver_sql(f'CREATE SCHEMA "{cls.test_schema}"')

            cls.engine = create_engine(
                url,
                connect_args={"options": f"-c search_path={cls.test_schema}"},
                pool_size=5,
                max_overflow=5,
            )
            Base.metadata.create_all(
                cls.engine,
                tables=[
                    Business.__table__,
                    Customer.__table__,
                    ConversationSession.__table__,
                    ConversationMessage.__table__,
                    ConversationTurn.__table__,
                    ConversationToolOperation.__table__,
                ],
            )
            with cls.engine.begin() as connection:
                context = MigrationContext.configure(connection)
                with Operations.context(context):
                    _COMMIT_FENCE_MIGRATION.upgrade()
            with cls.engine.connect() as connection:
                database_name, current_schema = connection.execute(
                    text("SELECT current_database(), current_schema()")
                ).one()
                if (
                    database_name != "receptiai_test"
                    or current_schema != cls.test_schema
                ):
                    raise RuntimeError(
                        "PostgreSQL test connection is outside its isolated schema."
                    )
        except Exception:
            cls.base_engine.dispose()
            engine = getattr(cls, "engine", None)
            if engine is not None:
                engine.dispose()
            raise

    @classmethod
    def tearDownClass(cls):
        for engine_name in ("engine", "base_engine"):
            engine = getattr(cls, engine_name, None)
            if engine is not None:
                engine.dispose()

    def setUp(self):
        self.namespace = uuid4().hex
        self.now = datetime.now(timezone.utc)
        with Session(self.engine) as db:
            business = Business(
                slug=f"turn-pg-{self.namespace}",
                name=f"Turn test {self.namespace[:8]}",
                industry="Testing",
                phone=f"9{self.namespace[:9]}",
                email=f"{self.namespace}@example.test",
            )
            db.add(business)
            db.flush()
            self.business_id = business.id
            conversation, _credential = create_conversation_session(
                db,
                business.id,
                expires_in=timedelta(hours=1),
                channel="website",
                channel_identity=f"identity-{self.namespace}",
                now=self.now,
            )
            self.session_id = conversation.id

    def _claim_in_worker(self, barrier, *, key, message="Hello"):
        with Session(self.engine) as db:
            database_name, current_schema = db.execute(
                text("SELECT current_database(), current_schema()")
            ).one()
            if (
                database_name != "receptiai_test"
                or current_schema != self.test_schema
            ):
                raise AssertionError("Worker session escaped its isolated schema.")
            barrier.wait(timeout=10)
            try:
                claim = claim_conversation_turn(
                    db,
                    business_id=self.business_id,
                    session_id=self.session_id,
                    channel="website",
                    message=message,
                    idempotency_key=key,
                    now=self.now,
                )
                return "claimed", claim, None
            except HTTPException as exc:
                return "rejected", None, exc

    def _run_two_workers(self, *, keys, messages=None):
        barrier = threading.Barrier(2)
        messages = messages or ["Hello", "Hello"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(
                    self._claim_in_worker,
                    barrier,
                    key=keys[index],
                    message=messages[index],
                )
                for index in range(2)
            ]
            return [future.result(timeout=30) for future in futures]

    def _assert_one_claim_one_conflict(self, outcomes, *, retry_after):
        claimed = [result for result in outcomes if result[0] == "claimed"]
        rejected = [result for result in outcomes if result[0] == "rejected"]
        self.assertEqual(len(claimed), 1)
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0][2].status_code, 409)
        if retry_after:
            self.assertIn("Retry-After", rejected[0][2].headers)
        return claimed[0][1]

    def test_same_idempotency_key_is_claimed_by_only_one_worker(self):
        outcomes = self._run_two_workers(keys=["duplicate-key", "duplicate-key"])
        self._assert_one_claim_one_conflict(outcomes, retry_after=True)
        self._assert_single_turn_and_user_event()

    def test_distinct_requests_cannot_claim_one_session_concurrently(self):
        outcomes = self._run_two_workers(keys=["first-key", "second-key"])
        self._assert_one_claim_one_conflict(outcomes, retry_after=True)
        self._assert_single_turn_and_user_event()

    def test_simultaneous_same_key_with_different_content_is_rejected(self):
        outcomes = self._run_two_workers(
            keys=["shared-key", "shared-key"],
            messages=["First content", "Different content"],
        )
        self._assert_one_claim_one_conflict(outcomes, retry_after=False)
        rejected = next(result[2] for result in outcomes if result[0] == "rejected")
        self.assertEqual(
            rejected.detail,
            "Idempotency-Key was already used with different content.",
        )
        self._assert_single_turn_and_user_event()

    def test_concurrent_workers_execute_one_durable_tool_operation(self):
        with Session(self.engine) as db:
            claim = claim_conversation_turn(
                db,
                business_id=self.business_id,
                session_id=self.session_id,
                channel="website",
                message="Create the customer.",
                idempotency_key=f"tool-{self.namespace}",
                now=self.now,
            )
            call = {
                "id": f"provider-{self.namespace}",
                "name": "create_customer",
                "args": {
                    "name": "Concurrent Customer",
                    "phone": f"+1555{self.namespace[:8]}",
                    "email": f"{self.namespace}@example.test",
                },
                "type": "tool_call",
            }
            persist_tool_call_batch(
                db,
                claim,
                AIMessage(content="", tool_calls=[call]),
            )

        barrier = threading.Barrier(2)
        executions = []
        executions_lock = threading.Lock()
        operation_session_factory = sessionmaker(
            bind=self.engine,
            expire_on_commit=False,
        )

        def worker():
            with Session(self.engine) as context_db:
                context = AgentContext(
                    db=context_db,
                    business_id=self.business_id,
                    session_id=self.session_id,
                    turn_claim=claim,
                    operation_session_factory=operation_session_factory,
                )
                token = set_context(context)
                try:
                    barrier.wait(timeout=10)

                    def execute(request):
                        tool_context = get_context()
                        database_name, current_schema = tool_context.db.execute(
                            text("SELECT current_database(), current_schema()")
                        ).one()
                        if (
                            database_name != "receptiai_test"
                            or current_schema != self.test_schema
                        ):
                            raise AssertionError(
                                "Tool worker escaped its isolated PostgreSQL schema."
                            )
                        with executions_lock:
                            executions.append(request.tool_call["id"])
                        customer = Customer(
                            business_id=self.business_id,
                            name="Concurrent Customer",
                            phone=f"+1555{self.namespace[:8]}",
                            email=f"{self.namespace}@example.test",
                        )
                        tool_context.db.add(customer)
                        tool_context.db.flush()
                        return ToolMessage(
                            content=json.dumps(
                                {
                                    "success": True,
                                    "data": {"customer_id": customer.id},
                                }
                            ),
                            tool_call_id=request.tool_call["id"],
                            name=request.tool_call["name"],
                        )

                    return wrap_tool_call(
                        SimpleNamespace(tool_call=call),
                        execute,
                    )
                finally:
                    reset_context(token)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(worker) for _ in range(2)]
            messages = [future.result(timeout=30) for future in results]

        self.assertEqual(len(executions), 1)
        self.assertTrue(all(message.status == "success" for message in messages))
        with Session(self.engine) as db:
            operation = db.scalar(
                select(ConversationToolOperation).where(
                    ConversationToolOperation.turn_id == claim.turn_id
                )
            )
            customer_count = db.scalar(
                select(func.count()).select_from(Customer).where(
                    Customer.business_id == self.business_id,
                    Customer.phone == f"+1555{self.namespace[:8]}",
                )
            )
            result_events = db.scalars(
                select(ConversationMessage).where(
                    ConversationMessage.turn_id == claim.turn_id,
                    ConversationMessage.event_type == "tool_result",
                )
            ).all()
        self.assertEqual(operation.status, "succeeded")
        self.assertEqual(customer_count, 1)
        self.assertEqual(len(result_events), 1)

    def _prepare_short_lease_tool_operation(self):
        key = f"fenced-tool-{self.namespace}"
        with Session(self.engine) as db:
            claim = claim_conversation_turn(
                db,
                business_id=self.business_id,
                session_id=self.session_id,
                channel="website",
                message="Create the customer.",
                idempotency_key=key,
            )
            mark_conversation_turn_execution_started(db, claim)
            call = {
                "id": f"provider-{self.namespace}",
                "name": "create_customer",
                "args": {
                    "name": "Fenced Customer",
                    "phone": f"+1555{self.namespace[:8]}",
                    "email": f"{self.namespace}@example.test",
                },
                "type": "tool_call",
            }
            persist_tool_call_batch(
                db,
                claim,
                AIMessage(content="", tool_calls=[call]),
            )
            db.execute(
                update(ConversationTurn)
                .where(ConversationTurn.id == claim.turn_id)
                .values(
                    lease_expires_at=func.clock_timestamp()
                    + text("INTERVAL '1 second'")
                )
            )
            db.commit()
        return claim, call, key

    def _wait_until_lease_expires(self, turn_id):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            with Session(self.engine) as db:
                expired = db.scalar(
                    select(
                        ConversationTurn.lease_expires_at
                        <= func.clock_timestamp()
                    ).where(ConversationTurn.id == turn_id)
                )
            if expired:
                return
            time.sleep(0.02)
        self.fail("The isolated PostgreSQL turn lease did not expire in time.")

    def _claim_recovered_turn(self, *, key):
        with Session(self.engine) as db:
            return claim_conversation_turn(
                db,
                business_id=self.business_id,
                session_id=self.session_id,
                channel="website",
                message="Create the customer.",
                idempotency_key=key,
            )

    def test_expired_inflight_mutation_rolls_back_before_takeover_and_heartbeat(self):
        claim, call, key = self._prepare_short_lease_tool_operation()
        mutation_started = threading.Event()
        release_mutation = threading.Event()
        waiter_barrier = threading.Barrier(3)
        heartbeat_ready = threading.Event()
        claimant_ready = threading.Event()
        operation_session_factory = sessionmaker(
            bind=self.engine,
            expire_on_commit=False,
        )

        def execute(request):
            context = get_context()
            customer = Customer(
                business_id=self.business_id,
                name="Fenced Customer",
                phone=f"+1555{self.namespace[:8]}",
                email=f"{self.namespace}@example.test",
            )
            context.db.add(customer)
            context.db.flush()
            mutation_started.set()
            if not release_mutation.wait(timeout=10):
                raise TimeoutError("Test did not release the in-flight mutation.")
            return ToolMessage(
                content=json.dumps(
                    {"success": True, "data": {"customer_id": customer.id}}
                ),
                tool_call_id=request.tool_call["id"],
                name=request.tool_call["name"],
            )

        def worker_a():
            with Session(self.engine) as context_db:
                context = AgentContext(
                    db=context_db,
                    business_id=self.business_id,
                    session_id=self.session_id,
                    turn_claim=claim,
                    operation_session_factory=operation_session_factory,
                )
                token = set_context(context)
                try:
                    return wrap_tool_call(
                        SimpleNamespace(tool_call=call),
                        execute,
                    )
                finally:
                    reset_context(token)

        def worker_heartbeat():
            with Session(self.engine) as db:
                heartbeat_ready.set()
                waiter_barrier.wait(timeout=10)
                return heartbeat_conversation_turn(db, claim)

        def worker_claim():
            claimant_ready.set()
            waiter_barrier.wait(timeout=10)
            try:
                return self._claim_recovered_turn(key=key)
            except HTTPException as exc:
                return exc

        with ThreadPoolExecutor(max_workers=3) as pool:
            worker_a_future = pool.submit(worker_a)
            self.assertTrue(mutation_started.wait(timeout=10))
            heartbeat_future = pool.submit(worker_heartbeat)
            claimant_future = pool.submit(worker_claim)
            self.assertTrue(heartbeat_ready.wait(timeout=10))
            self.assertTrue(claimant_ready.wait(timeout=10))
            waiter_barrier.wait(timeout=10)
            self._wait_until_lease_expires(claim.turn_id)
            self.assertFalse(heartbeat_future.done())
            self.assertFalse(claimant_future.done())
            release_mutation.set()

            with self.assertRaises(HTTPException) as raised:
                worker_a_future.result(timeout=10)
            self.assertEqual(raised.exception.status_code, 409)
            self.assertFalse(heartbeat_future.result(timeout=10))
            recovered = claimant_future.result(timeout=10)

        self.assertEqual(recovered.fencing_token, claim.fencing_token + 1)
        with Session(self.engine) as db:
            recover_pending_tool_operations(db, recovered)
        with Session(self.engine) as db:
            operation = db.scalar(
                select(ConversationToolOperation).where(
                    ConversationToolOperation.turn_id == claim.turn_id
                )
            )
            customer_count = db.scalar(
                select(func.count()).select_from(Customer).where(
                    Customer.business_id == self.business_id,
                    Customer.phone == f"+1555{self.namespace[:8]}",
                )
            )
            events = db.scalars(
                select(ConversationMessage)
                .where(ConversationMessage.turn_id == claim.turn_id)
                .order_by(ConversationMessage.sequence_no)
            ).all()
        self.assertEqual(customer_count, 0)
        self.assertEqual(operation.status, "failed")
        self.assertEqual(operation.error_code, "not_committed_before_recovery")
        self.assertEqual(
            [row.event_type for row in events],
            ["user_message", "tool_call", "tool_error"],
        )
        self.assertEqual(recovered.fencing_token, operation.claim_fencing_token)

    def test_commit_guard_rejects_expiry_after_final_check(self):
        claim, call, key = self._prepare_short_lease_tool_operation()
        append_started = threading.Event()
        operation_session_factory = sessionmaker(
            bind=self.engine,
            expire_on_commit=False,
        )
        original_append = conversation_tool_operation_service._append_tool_result

        def delayed_append(db, **kwargs):
            if kwargs["succeeded"]:
                append_started.set()
                db.execute(text("SELECT pg_sleep(1.5)"))
            return original_append(db, **kwargs)

        def execute(request):
            context = get_context()
            customer = Customer(
                business_id=self.business_id,
                name="Commit Guard Customer",
                phone=f"+1666{self.namespace[:8]}",
                email=f"commit-{self.namespace}@example.test",
            )
            context.db.add(customer)
            context.db.flush()
            return ToolMessage(
                content=json.dumps(
                    {"success": True, "data": {"customer_id": customer.id}}
                ),
                tool_call_id=request.tool_call["id"],
                name=request.tool_call["name"],
            )

        def worker_a():
            with Session(self.engine) as context_db:
                context = AgentContext(
                    db=context_db,
                    business_id=self.business_id,
                    session_id=self.session_id,
                    turn_claim=claim,
                    operation_session_factory=operation_session_factory,
                )
                token = set_context(context)
                try:
                    with patch.object(
                        conversation_tool_operation_service,
                        "_append_tool_result",
                        side_effect=delayed_append,
                    ):
                        return wrap_tool_call(
                            SimpleNamespace(tool_call=call),
                            execute,
                        )
                finally:
                    reset_context(token)

        with ThreadPoolExecutor(max_workers=2) as pool:
            worker_a_future = pool.submit(worker_a)
            self.assertTrue(append_started.wait(timeout=10))
            claimant_future = pool.submit(self._claim_recovered_turn, key=key)
            self._wait_until_lease_expires(claim.turn_id)
            self.assertFalse(claimant_future.done())
            with self.assertRaises(Exception) as raised:
                worker_a_future.result(timeout=10)
            self.assertIn("lease or fencing token", str(raised.exception).lower())
            recovered = claimant_future.result(timeout=10)

        self.assertEqual(recovered.fencing_token, claim.fencing_token + 1)
        with Session(self.engine) as db:
            customer_count = db.scalar(
                select(func.count()).select_from(Customer).where(
                    Customer.business_id == self.business_id,
                    Customer.phone == f"+1666{self.namespace[:8]}",
                )
            )
            operation = db.scalar(
                select(ConversationToolOperation).where(
                    ConversationToolOperation.turn_id == claim.turn_id
                )
            )
            result_count = db.scalar(
                select(func.count()).select_from(ConversationMessage).where(
                    ConversationMessage.turn_id == claim.turn_id,
                    ConversationMessage.event_type == "tool_result",
                )
            )
        self.assertEqual(customer_count, 0)
        self.assertEqual(operation.status, "pending")
        self.assertEqual(result_count, 0)
        with Session(self.engine) as db:
            recover_pending_tool_operations(db, recovered)
        with Session(self.engine) as db:
            operation = db.scalar(
                select(ConversationToolOperation).where(
                    ConversationToolOperation.turn_id == claim.turn_id
                )
            )
            result_types = db.scalars(
                select(ConversationMessage.event_type).where(
                    ConversationMessage.turn_id == claim.turn_id,
                    ConversationMessage.event_type.in_(("tool_result", "tool_error")),
                )
            ).all()
        self.assertEqual(operation.status, "failed")
        self.assertEqual(result_types, ["tool_error"])

    def test_heartbeat_after_lease_expiration_does_not_revive_turn(self):
        claim, _call, _key = self._prepare_short_lease_tool_operation()
        self._wait_until_lease_expires(claim.turn_id)
        with Session(self.engine) as db:
            self.assertFalse(heartbeat_conversation_turn(db, claim))
        with Session(self.engine) as db:
            turn = db.get(ConversationTurn, claim.turn_id)
            expired = db.scalar(
                select(
                    ConversationTurn.lease_expires_at <= func.clock_timestamp()
                ).where(ConversationTurn.id == claim.turn_id)
            )
        self.assertTrue(expired)
        self.assertEqual(turn.fencing_token, claim.fencing_token)

    def _assert_single_turn_and_user_event(self):
        with Session(self.engine) as db:
            turn_count = db.scalar(
                select(func.count()).select_from(ConversationTurn).where(
                    ConversationTurn.session_id == self.session_id
                )
            )
            user_event_count = db.scalar(
                select(func.count()).select_from(ConversationMessage).where(
                    ConversationMessage.session_id == self.session_id,
                    ConversationMessage.event_type == "user_message",
                )
            )
        self.assertEqual(turn_count, 1)
        self.assertEqual(user_event_count, 1)


if __name__ == "__main__":
    unittest.main()
