import hashlib
import json
import logging
import math
import re
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, TypeVar
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import func, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_conversation_settings
from app.models.conversation_message import ConversationMessage
from app.models.conversation_session import ConversationSession
from app.models.conversation_tool_operation import ConversationToolOperation
from app.models.conversation_turn import ConversationTurn
from app.services.conversation_service import _allocate_next_sequence


logger = logging.getLogger(__name__)
_SAFE_FAILURE_CODE = re.compile(r"[a-z0-9_]{1,64}\Z")
_T = TypeVar("_T")


@dataclass(frozen=True)
class ConversationTurnClaim:
    turn_id: str
    session_id: int
    business_id: int
    fencing_token: int
    attempt_count: int
    replayed: bool = False
    response: str | None = None


def _utc_now(value: datetime | None = None) -> datetime:
    instant = value or datetime.now(timezone.utc)
    if instant.tzinfo is None:
        return instant.replace(tzinfo=timezone.utc)
    return instant.astimezone(timezone.utc)


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _database_clock(db: Session):
    return (
        func.clock_timestamp()
        if db.bind.dialect.name == "postgresql"
        else func.current_timestamp()
    )


def _database_now(db: Session) -> datetime:
    instant = db.scalar(select(_database_clock(db)))
    if instant is None:
        raise RuntimeError("The database did not return its current time.")
    return _utc_now(instant)


def _lock_session_and_turn(
    db: Session,
    claim: ConversationTurnClaim,
) -> tuple[ConversationSession, ConversationTurn]:
    if db.bind.dialect.name == "sqlite":
        locked = db.execute(
            update(ConversationSession)
            .where(
                ConversationSession.id == claim.session_id,
                ConversationSession.business_id == claim.business_id,
            )
            .values(last_activity_at=ConversationSession.last_activity_at)
        )
        if locked.rowcount != 1:
            raise HTTPException(status_code=404, detail="Conversation session not found.")

    session = db.scalar(
        select(ConversationSession)
        .where(
            ConversationSession.id == claim.session_id,
            ConversationSession.business_id == claim.business_id,
        )
        .with_for_update()
    )
    if session is None:
        raise HTTPException(status_code=404, detail="Conversation session not found.")

    turn = db.scalar(
        select(ConversationTurn)
        .where(
            ConversationTurn.id == claim.turn_id,
            ConversationTurn.session_id == claim.session_id,
            ConversationTurn.business_id == claim.business_id,
        )
        .with_for_update()
    )
    if turn is None:
        raise HTTPException(status_code=404, detail="Conversation turn not found.")
    return session, turn


def _request_hash(
    *,
    business_id: int,
    channel: str,
    message: str,
) -> str:
    canonical = json.dumps(
        {
            "business_id": business_id,
            "channel": channel,
            "message": message,
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _validate_idempotency_key(key: str | None) -> str:
    if key is None:
        return secrets.token_urlsafe(32)
    if not isinstance(key, str) or not key.strip() or len(key) > 255:
        raise HTTPException(status_code=422, detail="Invalid Idempotency-Key header.")
    return key


def _close_read_transaction(db: Session) -> None:
    if not db.in_transaction():
        return
    if db.new or db.dirty or db.deleted:
        raise RuntimeError("Turn claiming requires a session without pending writes.")
    db.rollback()


def _validate_session_for_claim(
    db: Session,
    *,
    business_id: int,
    session_id: int,
    channel: str | None,
    now: datetime | None,
) -> ConversationSession:
    effective_now = _utc_now(now) if now is not None else _database_clock(db)
    conditions = [
        ConversationSession.id == session_id,
        ConversationSession.business_id == business_id,
        ConversationSession.status == "active",
        ConversationSession.expires_at > effective_now,
    ]
    if channel is not None:
        conditions.append(ConversationSession.channel == channel)
    updated = db.execute(
        update(ConversationSession)
        .where(*conditions)
        .values(last_activity_at=effective_now)
    )
    if updated.rowcount != 1:
        session = db.scalar(
            select(ConversationSession).where(
                ConversationSession.id == session_id,
                ConversationSession.business_id == business_id,
            )
        )
        if session is None or (channel is not None and session.channel != channel):
            raise HTTPException(status_code=404, detail="Conversation session not found.")
        if session.status != "active":
            raise HTTPException(
                status_code=409,
                detail="Conversation session is not active.",
            )
        checked_at = _utc_now(now) if now is not None else _database_now(db)
        if (
            _as_utc(session.expires_at) is None
            or _as_utc(session.expires_at) <= checked_at
        ):
            raise HTTPException(status_code=410, detail="Conversation session expired.")
        raise HTTPException(status_code=409, detail="Conversation session is unavailable.")

    session = db.scalar(
        select(ConversationSession)
        .where(*conditions[:2])
        .with_for_update()
    )
    if session is None:
        raise HTTPException(status_code=409, detail="Conversation session is unavailable.")
    return session


def _conflict_for_active_turn(turn: ConversationTurn, now: datetime) -> HTTPException:
    lease_expires = _as_utc(turn.lease_expires_at)
    retry_after = 1
    if turn.status == "running" and lease_expires is not None and lease_expires > now:
        retry_after = max(1, math.ceil((lease_expires - now).total_seconds()))
    return HTTPException(
        status_code=409,
        detail="Another conversation turn is currently active.",
        headers={"Retry-After": str(retry_after)},
    )


def _turn_claim(turn: ConversationTurn) -> ConversationTurnClaim:
    return ConversationTurnClaim(
        turn_id=turn.id,
        session_id=turn.session_id,
        business_id=turn.business_id,
        fencing_token=turn.fencing_token,
        attempt_count=turn.attempt_count,
    )


def _insert_user_event(
    db: Session,
    *,
    session_id: int,
    turn_id: str,
    message: str,
) -> None:
    db.add(
        ConversationMessage(
            session_id=session_id,
            sender="user",
            message=message,
            sequence_no=_allocate_next_sequence(db, session_id),
            event_type="user_message",
            turn_id=turn_id,
            idempotency_key=f"turn:{turn_id}:user",
        )
    )


def claim_conversation_turn(
    db: Session,
    *,
    business_id: int,
    session_id: int,
    channel: str,
    message: str,
    idempotency_key: str | None,
    now: datetime | None = None,
    _lock_retry_count: int = 0,
) -> ConversationTurnClaim:
    """Atomically claim, replay, or safely recover one session turn."""
    instant = _utc_now(now) if now is not None else None
    if not isinstance(message, str) or not message.strip():
        raise HTTPException(status_code=422, detail="Conversation message is required.")
    raw_key = _validate_idempotency_key(idempotency_key)
    key_hash = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
    content_hash = _request_hash(
        business_id=business_id,
        channel=channel,
        message=message,
    )
    settings = get_conversation_settings()
    terminal_failure = False
    result: ConversationTurnClaim | None = None

    _close_read_transaction(db)
    try:
        with db.begin():
            _validate_session_for_claim(
                db,
                business_id=business_id,
                session_id=session_id,
                channel=channel,
                now=instant,
            )
            instant = instant or _database_now(db)
            lease_expires = instant + settings.turn_lease_duration
            existing = db.scalar(
                select(ConversationTurn)
                .where(
                    ConversationTurn.session_id == session_id,
                    ConversationTurn.idempotency_key_hash == key_hash,
                )
                .with_for_update()
            )
            if existing is None and idempotency_key is None:
                existing = db.scalar(
                    select(ConversationTurn)
                    .where(
                        ConversationTurn.session_id == session_id,
                        ConversationTurn.request_hash == content_hash,
                        ConversationTurn.status.in_(("running", "recoverable")),
                    )
                    .order_by(ConversationTurn.created_at.desc())
                    .with_for_update()
                )
            if existing is not None:
                if existing.request_hash != content_hash:
                    raise HTTPException(
                        status_code=409,
                        detail="Idempotency-Key was already used with different content.",
                    )
                running_operation = db.scalar(
                    select(ConversationToolOperation.id)
                    .where(
                        ConversationToolOperation.turn_id == existing.id,
                        ConversationToolOperation.status == "running",
                    )
                    .limit(1)
                )
                if running_operation is not None:
                    raise HTTPException(
                        status_code=409,
                        detail="This turn requires operation reconciliation.",
                    )
                uncertain_operation = db.scalar(
                    select(ConversationToolOperation.id)
                    .where(
                        ConversationToolOperation.turn_id == existing.id,
                        ConversationToolOperation.status == "uncertain",
                    )
                    .limit(1)
                )
                if uncertain_operation is not None:
                    lease_end = _as_utc(existing.lease_expires_at)
                    lease_expired = (
                        existing.status == "failed"
                        or lease_end is None
                        or lease_end <= instant
                    )
                    recoverable_state = existing.status in {
                        "running",
                        "recoverable",
                        "failed",
                    }
                    if not recoverable_state or not lease_expired:
                        raise HTTPException(
                            status_code=409,
                            detail="This turn requires operation reconciliation.",
                        )
                if existing.status == "completed":
                    response_message = db.scalar(
                        select(ConversationMessage)
                        .where(
                            ConversationMessage.session_id == session_id,
                            ConversationMessage.turn_id == existing.id,
                            ConversationMessage.event_type == "assistant_message",
                        )
                        .order_by(ConversationMessage.sequence_no.desc())
                        .limit(1)
                    )
                    if response_message is None:
                        raise HTTPException(
                            status_code=409,
                            detail="The completed turn response is unavailable.",
                        )
                    result = ConversationTurnClaim(
                        turn_id=existing.id,
                        session_id=existing.session_id,
                        business_id=existing.business_id,
                        fencing_token=existing.fencing_token,
                        attempt_count=existing.attempt_count,
                        replayed=True,
                        response=response_message.message,
                    )
                elif (
                    existing.status == "failed"
                    and existing.failure_code != "execution_outcome_unknown"
                ):
                    raise HTTPException(
                        status_code=409,
                        detail="This turn failed and will not be automatically retried.",
                    )
                else:
                    lease_end = _as_utc(existing.lease_expires_at)
                    lease_expired = (
                        existing.status == "failed"
                        or lease_end is None
                        or lease_end <= instant
                    )
                    safe_to_recover = (
                        existing.status == "recoverable"
                        and existing.failure_code == "safe_to_retry"
                    ) or (
                        existing.status == "running"
                        and existing.failure_code in {"not_started", "execution_started"}
                        and lease_expired
                    ) or (
                        existing.status == "failed"
                        and existing.failure_code == "execution_outcome_unknown"
                        and lease_expired
                    )
                    if not safe_to_recover:
                        if existing.status == "running" and lease_expired:
                            existing.status = "failed"
                            existing.completed_at = instant
                            existing.lease_expires_at = None
                            existing.failure_code = "execution_outcome_unknown"
                            existing.updated_at = instant
                            terminal_failure = True
                        else:
                            raise _conflict_for_active_turn(existing, instant)
                    else:
                        if existing.attempt_count >= settings.turn_max_recoveries + 1:
                            existing.status = "failed"
                            existing.completed_at = instant
                            existing.lease_expires_at = None
                            existing.failure_code = "recovery_limit_exceeded"
                            existing.updated_at = instant
                            terminal_failure = True
                        else:
                            existing.status = "running"
                            existing.attempt_count += 1
                            existing.fencing_token += 1
                            existing.heartbeat_at = instant
                            existing.lease_expires_at = lease_expires
                            existing.failure_code = "not_started"
                            existing.completed_at = None
                            existing.updated_at = instant
                            result = _turn_claim(existing)
            else:
                unresolved_turn = db.scalar(
                    select(ConversationTurn.id)
                    .where(
                        ConversationTurn.session_id == session_id,
                        ConversationTurn.status == "failed",
                        ConversationTurn.failure_code == "execution_outcome_unknown",
                    )
                    .limit(1)
                )
                if unresolved_turn is not None:
                    raise HTTPException(
                        status_code=409,
                        detail="A previous turn requires operation reconciliation.",
                    )
                active_turn = db.scalar(
                    select(ConversationTurn)
                    .where(
                        ConversationTurn.session_id == session_id,
                        ConversationTurn.status.in_(("running", "recoverable")),
                    )
                    .order_by(ConversationTurn.created_at)
                    .with_for_update()
                )
                if active_turn is not None:
                    raise _conflict_for_active_turn(active_turn, instant)

                turn = ConversationTurn(
                    id=str(uuid4()),
                    business_id=business_id,
                    session_id=session_id,
                    idempotency_key_hash=key_hash,
                    request_hash=content_hash,
                    status="running",
                    created_at=instant,
                    updated_at=instant,
                    heartbeat_at=instant,
                    lease_expires_at=lease_expires,
                    attempt_count=1,
                    fencing_token=1,
                    failure_code="not_started",
                )
                db.add(turn)
                db.flush()
                _insert_user_event(
                    db,
                    session_id=session_id,
                    turn_id=turn.id,
                    message=message,
                )
                result = _turn_claim(turn)
    except OperationalError as exc:
        db.rollback()
        if (
            "locked" not in str(exc).casefold()
            or db.bind.dialect.name != "sqlite"
            or _lock_retry_count >= 2
        ):
            raise
        time.sleep(0.05)
        return claim_conversation_turn(
            db,
            business_id=business_id,
            session_id=session_id,
            channel=channel,
            message=message,
            idempotency_key=raw_key,
            now=instant,
            _lock_retry_count=_lock_retry_count + 1,
        )

    if terminal_failure:
        raise HTTPException(
            status_code=409,
            detail="This turn cannot be safely resumed.",
        )
    if result is None:
        raise RuntimeError("Turn claim completed without a result.")
    return result


def mark_conversation_turn_execution_started(
    db: Session,
    claim: ConversationTurnClaim,
    *,
    now: datetime | None = None,
) -> None:
    supplied_now = _utc_now(now) if now is not None else None
    settings = get_conversation_settings()
    _close_read_transaction(db)
    with db.begin():
        active_session, turn = _lock_session_and_turn(db, claim)
        instant = supplied_now or _database_now(db)
        if (
            active_session.status != "active"
            or _as_utc(active_session.expires_at) is None
            or _as_utc(active_session.expires_at) <= instant
            or turn.fencing_token != claim.fencing_token
            or turn.status != "running"
            or turn.failure_code != "not_started"
            or _as_utc(turn.lease_expires_at) is None
            or _as_utc(turn.lease_expires_at) <= instant
        ):
            raise HTTPException(
                status_code=409,
                detail="Turn ownership was lost before execution.",
            )
        turn.failure_code = "execution_started"
        turn.heartbeat_at = instant
        turn.lease_expires_at = instant + settings.turn_lease_duration
        turn.updated_at = instant
        db.flush()


def heartbeat_conversation_turn(
    db: Session,
    claim: ConversationTurnClaim,
) -> bool:
    _close_read_transaction(db)
    settings = get_conversation_settings()
    with db.begin():
        active_session, turn = _lock_session_and_turn(db, claim)
        instant = _database_now(db)
        if (
            active_session.status != "active"
            or _as_utc(active_session.expires_at) is None
            or _as_utc(active_session.expires_at) <= instant
            or turn.fencing_token != claim.fencing_token
            or turn.status != "running"
            or _as_utc(turn.lease_expires_at) is None
            or _as_utc(turn.lease_expires_at) <= instant
        ):
            return False

        turn.heartbeat_at = instant
        turn.lease_expires_at = instant + settings.turn_lease_duration
        turn.updated_at = instant
        db.flush()
    return True


def complete_conversation_turn(
    db: Session,
    claim: ConversationTurnClaim,
    *,
    response: str,
    now: datetime | None = None,
) -> None:
    if not isinstance(response, str):
        raise HTTPException(status_code=502, detail="Conversation response must be text.")
    supplied_now = _utc_now(now) if now is not None else None
    _close_read_transaction(db)
    with db.begin():
        _validate_session_for_claim(
            db,
            business_id=claim.business_id,
            session_id=claim.session_id,
            channel=None,
            now=supplied_now,
        )
        active_session, turn = _lock_session_and_turn(db, claim)
        instant = supplied_now or _database_now(db)
        if (
            active_session.status != "active"
            or _as_utc(active_session.expires_at) is None
            or _as_utc(active_session.expires_at) <= instant
            or turn.fencing_token != claim.fencing_token
            or turn.status != "running"
            or _as_utc(turn.lease_expires_at) is None
            or _as_utc(turn.lease_expires_at) <= instant
        ):
            raise HTTPException(
                status_code=409,
                detail="Turn ownership was lost before completion.",
            )
        turn.status = "completed"
        turn.completed_at = instant
        turn.lease_expires_at = None
        turn.failure_code = None
        turn.updated_at = instant
        db.flush()
        db.add(
            ConversationMessage(
                session_id=claim.session_id,
                sender="assistant",
                message=response,
                sequence_no=_allocate_next_sequence(db, claim.session_id),
                event_type="assistant_message",
                turn_id=claim.turn_id,
                idempotency_key=f"turn:{claim.turn_id}:assistant",
                created_at=instant,
            )
        )


def fail_conversation_turn(
    db: Session,
    claim: ConversationTurnClaim,
    *,
    failure_code: str,
    recoverable: bool,
    now: datetime | None = None,
) -> bool:
    if not _SAFE_FAILURE_CODE.fullmatch(failure_code):
        raise ValueError("Failure code must be a short, safe identifier.")
    if recoverable and failure_code != "safe_to_retry":
        raise ValueError("Only known pre-execution failures may be recoverable.")
    instant = _utc_now(now)
    db.rollback()
    values = {
        "status": "recoverable" if recoverable else "failed",
        "completed_at": None if recoverable else instant,
        "lease_expires_at": instant if recoverable else None,
        "failure_code": failure_code,
        "updated_at": instant,
    }
    updated = db.execute(
        update(ConversationTurn)
        .where(
            ConversationTurn.id == claim.turn_id,
            ConversationTurn.business_id == claim.business_id,
            ConversationTurn.session_id == claim.session_id,
            ConversationTurn.fencing_token == claim.fencing_token,
            ConversationTurn.status == "running",
        )
        .values(**values)
    )
    db.commit()
    return updated.rowcount == 1


def run_with_turn_heartbeat(
    db: Session,
    claim: ConversationTurnClaim,
    operation: Callable[[], _T],
) -> _T:
    settings = get_conversation_settings()
    bind = db.get_bind()
    session_factory = sessionmaker(bind=bind, expire_on_commit=False)
    stop_event = threading.Event()
    ownership_lost = threading.Event()

    def renew_lease() -> None:
        interval = settings.turn_heartbeat_interval.total_seconds()
        while not stop_event.wait(interval):
            try:
                with session_factory() as heartbeat_db:
                    if not heartbeat_conversation_turn(heartbeat_db, claim):
                        ownership_lost.set()
                        return
            except Exception as exc:
                logger.warning(
                    "Conversation turn heartbeat failed (%s).",
                    type(exc).__name__,
                )
                ownership_lost.set()
                return

    heartbeat_thread = threading.Thread(
        target=renew_lease,
        name=f"conversation-turn-heartbeat-{claim.turn_id[:8]}",
        daemon=True,
    )
    heartbeat_thread.start()
    try:
        result = operation()
    finally:
        stop_event.set()
        heartbeat_thread.join(timeout=settings.turn_heartbeat_interval.total_seconds() + 1)

    if ownership_lost.is_set():
        raise HTTPException(
            status_code=409,
            detail="Turn ownership was lost during execution.",
        )
    return result
