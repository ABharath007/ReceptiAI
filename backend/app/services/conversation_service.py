"""Transactional operations for SQL-backed conversation sessions and events.

The older ``create_session`` and ``add_message`` functions remain as
compatibility entry points for the current agent. New public conversation code
should use the credential-based operations in this module.
"""

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import secrets
import sqlite3
import time

from fastapi import HTTPException
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.config import get_conversation_settings
from app.models.business import Business
from app.models.customer import Customer
from app.models.conversation_session import ConversationSession
from app.models.conversation_message import ConversationMessage
from app.models.conversation_summary import ConversationSummary
from app.models.conversation_turn import ConversationTurn


WEB_CHANNEL = "web"
WEBSITE_CHANNEL = "website"
WHATSAPP_CHANNEL = "whatsapp"
SUPPORTED_CHANNELS = {WEB_CHANNEL, WEBSITE_CHANNEL, WHATSAPP_CHANNEL}
EVENT_TYPE_ALIASES = {
    "user": "user_message",
    "user_message": "user_message",
    "assistant": "assistant_message",
    "assistant_message": "assistant_message",
    "tool_call": "tool_call",
    "tool_result": "tool_result",
    "tool_error": "tool_error",
    "legacy": "legacy_message",
    "legacy_message": "legacy_message",
}
MAX_SEQUENCE_RETRIES = 3


def _utc_now(value: datetime | None = None) -> datetime:
    instant = value or datetime.now(timezone.utc)
    if instant.tzinfo is None or instant.utcoffset() is None:
        raise ValueError("Conversation service time must be timezone-aware.")
    return instant.astimezone(timezone.utc)


def _database_datetime_as_utc(value: datetime | None) -> datetime | None:
    """Interpret timezone-less DB values as UTC values written by this service.

    SQLite and MySQL DATETIME may discard the timezone marker. This service
    writes UTC instants, so restoring UTC on retrieval preserves that instant
    without converting a naive value from an unrelated local timezone.
    """
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _new_web_credential() -> str:
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")


def _validate_channel(channel: str) -> None:
    if channel not in SUPPORTED_CHANNELS:
        raise HTTPException(status_code=422, detail="Unsupported conversation channel.")


def _validate_ttl(expires_in: timedelta) -> None:
    if not isinstance(expires_in, timedelta) or expires_in.total_seconds() <= 0:
        raise HTTPException(
            status_code=422,
            detail="A positive conversation expiry duration is required.",
        )


def _business_or_404(db: Session, business_id: int) -> Business:
    business = db.scalar(select(Business).where(Business.id == business_id))
    if business is None:
        raise HTTPException(status_code=404, detail="Business not found.")
    return business


def _session_or_404(
    db: Session,
    *,
    session_id: int,
    business_id: int,
    lock: bool = False,
) -> ConversationSession:
    statement = select(ConversationSession).where(
        ConversationSession.id == session_id,
        ConversationSession.business_id == business_id,
    )
    if lock:
        statement = statement.with_for_update()
    session = db.scalar(statement.execution_options(populate_existing=True))
    if session is None:
        raise HTTPException(status_code=404, detail="Conversation session not found.")
    return session


def _expire_locked_session(
    db: Session,
    session: ConversationSession,
    now: datetime,
) -> None:
    session.status = "expired"
    session.ended_at = now
    session.access_token_hash = None
    session.active_identity_hash = None
    session.customer_verified_at = None
    session.verified_phone_hash = None
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise


def _validate_active(
    db: Session,
    session: ConversationSession,
    now: datetime,
) -> None:
    if session.status != "active":
        db.rollback()
        raise HTTPException(status_code=409, detail="Conversation session is not active.")

    expires_at = _database_datetime_as_utc(session.expires_at)
    if expires_at is not None and expires_at <= now:
        _expire_locked_session(db, session, now)
        raise HTTPException(status_code=410, detail="Conversation session has expired.")


def _atomic_touch_active_session(
    db: Session,
    *,
    session_id: int,
    business_id: int,
    now: datetime,
    require_expiry: bool = False,
) -> ConversationSession:
    expiry_condition = (
        ConversationSession.expires_at > now
        if require_expiry
        else or_(ConversationSession.expires_at.is_(None), ConversationSession.expires_at > now)
    )
    statement = (
        update(ConversationSession)
        .where(
            ConversationSession.id == session_id,
            ConversationSession.business_id == business_id,
            ConversationSession.status == "active",
            expiry_condition,
        )
        .values(last_activity_at=now)
        .execution_options(synchronize_session=False)
    )
    try:
        result = db.execute(statement)
        if result.rowcount == 1:
            session = _session_or_404(
                db,
                session_id=session_id,
                business_id=business_id,
                lock=True,
            )
            return session

        db.rollback()
        session = _session_or_404(
            db,
            session_id=session_id,
            business_id=business_id,
            lock=True,
        )
        if session.status == "active":
            expires_at = _database_datetime_as_utc(session.expires_at)
            if expires_at is not None and expires_at <= now:
                _expire_locked_session(db, session, now)
                raise HTTPException(status_code=410, detail="Conversation session has expired.")
            if require_expiry and expires_at is None:
                _expire_locked_session(db, session, now)
                raise HTTPException(status_code=410, detail="Conversation session has expired.")
        raise HTTPException(status_code=409, detail="Conversation session is not active.")
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise


def create_conversation_session(
    db: Session,
    business_id: int,
    *,
    expires_in: timedelta,
    channel: str = WEB_CHANNEL,
    channel_identity: str | None = None,
    customer_id: int | None = None,
    now: datetime | None = None,
) -> tuple[ConversationSession, str]:
    """Create an active browser conversation and return its raw credential once.

    ``channel_identity`` is an optional stable identity supplied by trusted
    internal context. It is hashed with business/channel domain separation. If
    absent, the fresh credential itself supplies the unique web identity.
    Callers must pass their configured TTL explicitly.
    """
    _validate_channel(channel)
    _validate_ttl(expires_in)
    instant = _utc_now(now)
    _business_or_404(db, business_id)

    if customer_id is not None:
        customer = db.scalar(
            select(Customer).where(
                Customer.id == customer_id,
                Customer.business_id == business_id,
            )
        )
        if customer is None:
            raise HTTPException(status_code=404, detail="Customer not found.")

    credential = _new_web_credential()
    credential_hash = _hash(credential)
    identity_value = credential if channel_identity is None else channel_identity
    if not isinstance(identity_value, str) or not identity_value:
        raise HTTPException(status_code=422, detail="Invalid channel identity.")
    identity_hash = _hash(
        f"receptiai-conversation-identity\0{business_id}\0{channel}\0{identity_value}"
    )

    for attempt in range(MAX_SEQUENCE_RETRIES):
        try:
            # Release a stale identity before attempting to claim it again.
            stale = db.scalars(
                select(ConversationSession)
                .where(
                    ConversationSession.business_id == business_id,
                    ConversationSession.channel == channel,
                    ConversationSession.active_identity_hash == identity_hash,
                    ConversationSession.status == "active",
                )
                .with_for_update()
            ).all()
            for existing in stale:
                expires_at = _database_datetime_as_utc(existing.expires_at)
                if expires_at is not None and expires_at <= instant:
                    existing.status = "expired"
                    existing.ended_at = instant
                    existing.access_token_hash = None
                    existing.active_identity_hash = None
                    existing.customer_verified_at = None
                    existing.verified_phone_hash = None
                else:
                    db.rollback()
                    raise HTTPException(
                        status_code=409,
                        detail="An active conversation already exists for this identity.",
                    )

            conversation = ConversationSession(
                business_id=business_id,
                customer_id=customer_id,
                channel=channel,
                status="active",
                access_token_hash=credential_hash,
                channel_identity_hash=identity_hash,
                active_identity_hash=identity_hash,
                started_at=instant,
                last_activity_at=instant,
                expires_at=instant + expires_in,
            )
            db.add(conversation)
            db.commit()
            db.refresh(conversation)
            return conversation, credential
        except HTTPException:
            db.rollback()
            raise
        except IntegrityError as exc:
            db.rollback()
            if _is_unique_violation(exc):
                raise HTTPException(
                    status_code=409,
                    detail="A conversation with this identity already exists.",
                ) from exc
            raise
        except OperationalError as exc:
            db.rollback()
            # SQLite does not offer row-level FOR UPDATE. Its file-level write
            # lock can briefly reject a competing creator; retry before giving
            # up. MySQL/PostgreSQL serialize the identity row/constraint.
            if not _is_sqlite_lock_error(exc) or attempt + 1 == MAX_SEQUENCE_RETRIES:
                raise
            time.sleep(0.02 * (attempt + 1))
        except Exception:
            db.rollback()
            raise
    raise HTTPException(
        status_code=409,
        detail="Could not create a conversation for this identity.",
    )


def resume_conversation_session(
    db: Session,
    *,
    business_id: int,
    channel: str,
    credential: str,
    expires_in: timedelta | None = None,
    now: datetime | None = None,
) -> ConversationSession:
    """Validate a credential scoped to one business and channel, then slide expiry."""
    _validate_channel(channel)
    inactivity_ttl = (
        expires_in
        if expires_in is not None
        else get_conversation_settings().session_ttl
    )
    _validate_ttl(inactivity_ttl)
    instant = _utc_now(now)
    if not isinstance(credential, str) or not credential:
        raise HTTPException(status_code=404, detail="Conversation session not found.")
    credential_hash = _hash(credential)

    try:
        updated = db.execute(
            update(ConversationSession)
            .where(
                ConversationSession.business_id == business_id,
                ConversationSession.channel == channel,
                ConversationSession.access_token_hash == credential_hash,
                ConversationSession.status == "active",
                ConversationSession.expires_at > instant,
            )
            .values(
                last_activity_at=instant,
                expires_at=instant + inactivity_ttl,
            )
            .execution_options(synchronize_session=False)
        )
        if updated.rowcount == 1:
            session = db.scalar(
                select(ConversationSession)
                .where(
                    ConversationSession.business_id == business_id,
                    ConversationSession.channel == channel,
                    ConversationSession.access_token_hash == credential_hash,
                )
                .execution_options(populate_existing=True)
            )
            if session is None:
                db.rollback()
                raise HTTPException(status_code=404, detail="Conversation session not found.")
            db.commit()
            return session

        db.rollback()
        session = db.scalar(
            select(ConversationSession)
            .where(
                ConversationSession.business_id == business_id,
                ConversationSession.channel == channel,
                ConversationSession.access_token_hash == credential_hash,
            )
            .with_for_update()
        )
        if session is None:
            raise HTTPException(status_code=404, detail="Conversation session not found.")
        expires_at = _database_datetime_as_utc(session.expires_at)
        if session.status == "active" and (expires_at is None or expires_at <= instant):
            _expire_locked_session(db, session, instant)
            raise HTTPException(status_code=410, detail="Conversation session has expired.")
        raise HTTPException(status_code=409, detail="Conversation session is not active.")
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise


def find_active_session_by_credential(
    db: Session,
    *,
    business_id: int,
    credential: str,
    now: datetime | None = None,
) -> ConversationSession | None:
    """Return the active, unexpired session for a raw credential, or None.

    Read-only: performs no writes and does not slide session expiry.
    """
    instant = _utc_now(now)
    if not isinstance(credential, str) or not credential:
        return None
    return db.scalar(
        select(ConversationSession).where(
            ConversationSession.business_id == business_id,
            ConversationSession.access_token_hash == _hash(credential),
            ConversationSession.status == "active",
            ConversationSession.expires_at > instant,
        )
    )


def resume_or_create_conversation_session(
    db: Session,
    business_id: int,
    *,
    channel: str,
    channel_identity: str,
    expires_in: timedelta,
    now: datetime | None = None,
) -> ConversationSession:
    """Resume the active session for a channel identity or create one.

    Unlike ``resume_conversation_session`` this does not require the raw
    session credential: server-to-server channels (for example the
    development WhatsApp simulator) prove identity through the provider-
    asserted sender value, which is hashed with the same business/channel
    domain separation used at creation time. The raw credential generated
    for a new session is discarded — it is never exposed to the caller.
    """
    _validate_channel(channel)
    _validate_ttl(expires_in)
    instant = _utc_now(now)
    if not isinstance(channel_identity, str) or not channel_identity:
        raise HTTPException(status_code=422, detail="Invalid channel identity.")
    identity_hash = _hash(
        f"receptiai-conversation-identity\0{business_id}\0{channel}\0{channel_identity}"
    )

    for attempt in range(MAX_SEQUENCE_RETRIES):
        session = db.scalar(
            select(ConversationSession)
            .where(
                ConversationSession.business_id == business_id,
                ConversationSession.channel == channel,
                ConversationSession.active_identity_hash == identity_hash,
                ConversationSession.status == "active",
            )
            .with_for_update()
        )
        if session is not None:
            expires_at = _database_datetime_as_utc(session.expires_at)
            if expires_at is not None and expires_at > instant:
                session.last_activity_at = instant
                session.expires_at = instant + expires_in
                db.commit()
                db.refresh(session)
                return session
            # Expired identity: fall through — create_conversation_session
            # expires the stale row under the same lock before inserting.

        try:
            session, _credential = create_conversation_session(
                db,
                business_id,
                expires_in=expires_in,
                channel=channel,
                channel_identity=channel_identity,
                now=instant,
            )
            return session
        except HTTPException as exc:
            if exc.status_code == 409 and attempt + 1 < MAX_SEQUENCE_RETRIES:
                # A concurrent request claimed this identity between our
                # lookup and insert; loop back and resume its session.
                continue
            raise
    raise HTTPException(
        status_code=409,
        detail="Could not resolve a conversation for this identity.",
    )


def validate_conversation_session_for_turn(
    db: Session,
    *,
    session_id: int,
    business_id: int,
    channel: str,
    now: datetime | None = None,
) -> ConversationSession:
    """Revalidate trusted session context before loading or executing a turn."""
    _validate_channel(channel)
    instant = _utc_now(now)
    session = _session_or_404(
        db,
        session_id=session_id,
        business_id=business_id,
    )
    if session.channel != channel:
        raise HTTPException(status_code=404, detail="Conversation session not found.")
    if session.status != "active":
        raise HTTPException(status_code=409, detail="Conversation session is not active.")

    expires_at = _database_datetime_as_utc(session.expires_at)
    if expires_at is None or expires_at <= instant:
        raise HTTPException(status_code=410, detail="Conversation session has expired.")
    return session


def close_conversation_session(
    db: Session,
    *,
    business_id: int,
    session_id: int,
    now: datetime | None = None,
) -> ConversationSession:
    instant = _utc_now(now)
    try:
        result = db.execute(
            update(ConversationSession)
            .where(
                ConversationSession.id == session_id,
                ConversationSession.business_id == business_id,
                ConversationSession.status == "active",
                or_(ConversationSession.expires_at.is_(None), ConversationSession.expires_at > instant),
            )
            .values(
                status="closed",
                ended_at=instant,
                last_activity_at=instant,
                access_token_hash=None,
                active_identity_hash=None,
                customer_verified_at=None,
                verified_phone_hash=None,
            )
            .execution_options(synchronize_session=False)
        )
        if result.rowcount == 1:
            session = _session_or_404(
                db, session_id=session_id, business_id=business_id
            )
            db.commit()
            return session

        db.rollback()
        session = _session_or_404(
            db, session_id=session_id, business_id=business_id, lock=True
        )
        expiry = _database_datetime_as_utc(session.expires_at)
        if session.status == "active" and expiry is not None and expiry <= instant:
            _expire_locked_session(db, session, instant)
            raise HTTPException(status_code=410, detail="Conversation session has expired.")
        raise HTTPException(status_code=409, detail="Conversation session is not active.")
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise


def expire_conversation_session(
    db: Session,
    *,
    business_id: int,
    session_id: int,
    now: datetime | None = None,
) -> ConversationSession:
    instant = _utc_now(now)
    try:
        result = db.execute(
            update(ConversationSession)
            .where(
                ConversationSession.id == session_id,
                ConversationSession.business_id == business_id,
                ConversationSession.status == "active",
                ConversationSession.expires_at <= instant,
            )
            .values(
                status="expired",
                ended_at=instant,
                access_token_hash=None,
                active_identity_hash=None,
                customer_verified_at=None,
                verified_phone_hash=None,
            )
            .execution_options(synchronize_session=False)
        )
        if result.rowcount == 1:
            session = _session_or_404(
                db, session_id=session_id, business_id=business_id
            )
            db.commit()
            return session

        db.rollback()
        session = _session_or_404(
            db, session_id=session_id, business_id=business_id
        )
        if session.status != "active":
            raise HTTPException(status_code=409, detail="Conversation session is not active.")
        raise HTTPException(status_code=409, detail="Conversation session has not expired.")
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise


def attach_customer_to_conversation(
    db: Session,
    *,
    business_id: int,
    session_id: int,
    customer_id: int,
    now: datetime | None = None,
) -> ConversationSession:
    instant = _utc_now(now)
    try:
        customer_exists = db.scalar(
            select(Customer.id).where(
                Customer.id == customer_id,
                Customer.business_id == business_id,
            )
        )
        if customer_exists is None:
            raise HTTPException(status_code=404, detail="Customer not found.")

        result = db.execute(
            update(ConversationSession)
            .where(
                ConversationSession.id == session_id,
                ConversationSession.business_id == business_id,
                ConversationSession.status == "active",
                or_(ConversationSession.expires_at.is_(None), ConversationSession.expires_at > instant),
                or_(
                    ConversationSession.customer_id.is_(None),
                    ConversationSession.customer_id == customer_id,
                ),
            )
            .values(
                customer_id=customer_id,
                last_activity_at=instant,
                customer_verified_at=None,
                verified_phone_hash=None,
            )
            .execution_options(synchronize_session=False)
        )
        if result.rowcount == 1:
            session = _session_or_404(
                db, session_id=session_id, business_id=business_id
            )
            db.commit()
            return session

        db.rollback()
        session = _session_or_404(
            db, session_id=session_id, business_id=business_id, lock=True
        )
        _validate_active(db, session, instant)
        if session.customer_id not in (None, customer_id):
            raise HTTPException(
                status_code=409,
                detail="A different customer is already attached to this conversation.",
            )
        raise HTTPException(status_code=409, detail="Could not attach customer to conversation.")
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Customer does not belong to this business.")
    except Exception:
        db.rollback()
        raise


def _is_unique_violation(error: IntegrityError) -> bool:
    original = error.orig
    code = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
    if code == "23505":
        return True
    args = getattr(original, "args", ())
    if args and args[0] == 1062:
        return True
    return isinstance(original, sqlite3.IntegrityError) and "UNIQUE constraint failed" in str(original)


def _event_type(value: str) -> str:
    try:
        return EVENT_TYPE_ALIASES[value]
    except (KeyError, TypeError):
        raise HTTPException(status_code=422, detail="Unsupported conversation event type.")


def _find_replay(
    db: Session,
    *,
    session_id: int,
    idempotency_key: str | None,
    provider_message_id: str | None,
) -> ConversationMessage | None:
    matches = []
    if idempotency_key is not None:
        match = db.scalar(
            select(ConversationMessage).where(
                ConversationMessage.session_id == session_id,
                ConversationMessage.idempotency_key == idempotency_key,
            )
        )
        if match is not None:
            matches.append(match)
    if provider_message_id is not None:
        match = db.scalar(
            select(ConversationMessage).where(
                ConversationMessage.session_id == session_id,
                ConversationMessage.provider_message_id == provider_message_id,
            )
        )
        if match is not None and all(match.id != item.id for item in matches):
            matches.append(match)
    if len(matches) > 1:
        raise HTTPException(
            status_code=409,
            detail="Idempotency and provider identifiers refer to different events.",
        )
    return matches[0] if matches else None


def _allocate_next_sequence(db: Session, session_id: int) -> int:
    """Sequence old nullable events before assigning the next new sequence."""
    last_sequence = db.scalar(
        select(func.max(ConversationMessage.sequence_no)).where(
            ConversationMessage.session_id == session_id
        )
    ) or 0
    legacy_ids = db.scalars(
        select(ConversationMessage.id)
        .where(
            ConversationMessage.session_id == session_id,
            ConversationMessage.sequence_no.is_(None),
        )
        .order_by(ConversationMessage.id)
        .with_for_update()
    ).all()
    for message_id in legacy_ids:
        last_sequence += 1
        db.execute(
            update(ConversationMessage)
            .where(
                ConversationMessage.id == message_id,
                ConversationMessage.sequence_no.is_(None),
            )
            .values(sequence_no=last_sequence)
        )
    return last_sequence + 1


def _same_event(
    existing: ConversationMessage,
    *,
    sender: str,
    message: str,
    event_type: str,
    tool_calls,
    event_data,
    tool_call_id: str | None,
    tool_name: str | None,
    turn_id: str | None,
    tool_operation_id: str | None,
) -> bool:
    return all(
        (
            existing.sender == sender,
            existing.message == message,
            existing.event_type == event_type,
            existing.tool_calls == tool_calls,
            existing.event_data == event_data,
            existing.tool_call_id == tool_call_id,
            existing.tool_name == tool_name,
            existing.turn_id == turn_id,
            existing.tool_operation_id == tool_operation_id,
        )
    )


def append_conversation_event_in_transaction(
    db: Session,
    *,
    business_id: int,
    session_id: int,
    sender: str,
    message: str,
    event_type: str,
    tool_calls=None,
    event_data=None,
    tool_call_id: str | None = None,
    tool_name: str | None = None,
    turn_id: str | None = None,
    tool_operation_id: str | None = None,
    idempotency_key: str | None = None,
    provider_message_id: str | None = None,
    allow_inactive_session: bool = False,
) -> tuple[ConversationMessage, bool]:
    """Append an event without committing the caller's transaction."""
    stored_event_type = _event_type(event_type)
    session_conditions = [
        ConversationSession.id == session_id,
        ConversationSession.business_id == business_id,
    ]
    if not allow_inactive_session:
        session_conditions.append(ConversationSession.status == "active")
    if db.scalar(select(ConversationSession.id).where(*session_conditions)) is None:
        raise HTTPException(status_code=404, detail="Conversation session not found.")
    if turn_id is not None and db.scalar(
        select(ConversationTurn.id).where(
            ConversationTurn.id == turn_id,
            ConversationTurn.business_id == business_id,
            ConversationTurn.session_id == session_id,
        )
    ) is None:
        raise HTTPException(status_code=404, detail="Conversation turn not found.")
    if not isinstance(sender, str) or not sender or len(sender) > 50:
        raise HTTPException(status_code=422, detail="Invalid conversation sender.")
    if not isinstance(message, str):
        raise HTTPException(status_code=422, detail="Conversation message must be text.")
    for value, name in (
        (idempotency_key, "idempotency key"),
        (provider_message_id, "provider message ID"),
    ):
        if value is not None and (not value or len(value) > 255):
            raise HTTPException(status_code=422, detail=f"Invalid {name}.")

    replay = _find_replay(
        db,
        session_id=session_id,
        idempotency_key=idempotency_key,
        provider_message_id=provider_message_id,
    )
    if replay is not None:
        if not _same_event(
            replay,
            sender=sender,
            message=message,
            event_type=stored_event_type,
            tool_calls=tool_calls,
            event_data=event_data,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            turn_id=turn_id,
            tool_operation_id=tool_operation_id,
        ):
            raise HTTPException(
                status_code=409,
                detail="The event identifier was already used for different content.",
            )
        return replay, False

    conversation_message = ConversationMessage(
        session_id=session_id,
        sender=sender,
        message=message,
        sequence_no=_allocate_next_sequence(db, session_id),
        event_type=stored_event_type,
        tool_calls=tool_calls,
        event_data=event_data,
        tool_call_id=tool_call_id,
        tool_name=tool_name,
        turn_id=turn_id,
        tool_operation_id=tool_operation_id,
        idempotency_key=idempotency_key,
        provider_message_id=provider_message_id,
    )
    db.add(conversation_message)
    db.flush()
    return conversation_message, True


def append_conversation_event(
    db: Session,
    *,
    business_id: int,
    session_id: int,
    sender: str,
    message: str,
    event_type: str,
    tool_calls=None,
    event_data=None,
    tool_call_id: str | None = None,
    tool_name: str | None = None,
    turn_id: str | None = None,
    tool_operation_id: str | None = None,
    idempotency_key: str | None = None,
    provider_message_id: str | None = None,
    now: datetime | None = None,
) -> tuple[ConversationMessage, bool]:
    """Append an event and return ``(event, created)`` for retry-safe callers."""
    instant = _utc_now(now)
    stored_event_type = _event_type(event_type)
    if not isinstance(sender, str) or not sender or len(sender) > 50:
        raise HTTPException(status_code=422, detail="Invalid conversation sender.")
    if not isinstance(message, str):
        raise HTTPException(status_code=422, detail="Conversation message must be text.")
    for value, name in (
        (idempotency_key, "idempotency key"),
        (provider_message_id, "provider message ID"),
    ):
        if value is not None and (not value or len(value) > 255):
            raise HTTPException(status_code=422, detail=f"Invalid {name}.")

    for attempt in range(MAX_SEQUENCE_RETRIES):
        try:
            _atomic_touch_active_session(
                db,
                session_id=session_id,
                business_id=business_id,
                now=instant,
            )
            replay = _find_replay(
                db,
                session_id=session_id,
                idempotency_key=idempotency_key,
                provider_message_id=provider_message_id,
            )
            if replay is not None:
                if not _same_event(
                    replay,
                    sender=sender,
                    message=message,
                    event_type=stored_event_type,
                    tool_calls=tool_calls,
                    event_data=event_data,
                    tool_call_id=tool_call_id,
                    tool_name=tool_name,
                    turn_id=turn_id,
                    tool_operation_id=tool_operation_id,
                ):
                    db.rollback()
                    raise HTTPException(
                        status_code=409,
                        detail="The event identifier was already used for different content.",
                    )
                db.commit()
                return replay, False

            conversation_message = ConversationMessage(
                session_id=session_id,
                sender=sender,
                message=message,
                sequence_no=_allocate_next_sequence(db, session_id),
                event_type=stored_event_type,
                tool_calls=tool_calls,
                event_data=event_data,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                turn_id=turn_id,
                tool_operation_id=tool_operation_id,
                idempotency_key=idempotency_key,
                provider_message_id=provider_message_id,
            )
            db.add(conversation_message)
            db.commit()
            db.refresh(conversation_message)
            return conversation_message, True
        except HTTPException:
            db.rollback()
            raise
        except IntegrityError as exc:
            db.rollback()
            if not _is_unique_violation(exc):
                raise
            replay = _find_replay(
                db,
                session_id=session_id,
                idempotency_key=idempotency_key,
                provider_message_id=provider_message_id,
            )
            if replay is not None:
                if _same_event(
                    replay,
                    sender=sender,
                    message=message,
                    event_type=stored_event_type,
                    tool_calls=tool_calls,
                    event_data=event_data,
                    tool_call_id=tool_call_id,
                    tool_name=tool_name,
                    turn_id=turn_id,
                    tool_operation_id=tool_operation_id,
                ):
                    return replay, False
                raise HTTPException(
                    status_code=409,
                    detail="The event identifier was already used for different content.",
                ) from exc
            if attempt + 1 == MAX_SEQUENCE_RETRIES:
                raise HTTPException(
                    status_code=409,
                    detail="Could not allocate a unique conversation sequence number.",
                ) from exc
            db.rollback()
        except OperationalError as exc:
            db.rollback()
            # SQLite has no row-level FOR UPDATE. Its first write serializes
            # appends; retry only transient lock errors, and never hide others.
            if not _is_sqlite_lock_error(exc) or attempt + 1 == MAX_SEQUENCE_RETRIES:
                raise
            time.sleep(0.02 * (attempt + 1))
    raise HTTPException(status_code=409, detail="Could not append conversation event.")


def _is_sqlite_lock_error(error: OperationalError) -> bool:
    return isinstance(error.orig, sqlite3.OperationalError) and "locked" in str(error.orig).lower()


def validate_business(db: Session, business_id: int) -> Business:
    return _business_or_404(db, business_id)


def create_session(db: Session, business_id: int, customer_id: int) -> ConversationSession:
    """Compatibility operation for the existing agent; not public auth.

    .. deprecated::
        Legacy helper with no production callers. It creates sessions
        without credentials, channel identity, or ``expires_at``, so the
        resulting session cannot run a validated conversation turn
        (``validate_conversation_session_for_turn`` rejects a missing
        expiry). Use ``create_conversation_session`` instead.
    """
    _business_or_404(db, business_id)
    customer = db.scalar(
        select(Customer).where(
            Customer.id == customer_id,
            Customer.business_id == business_id,
        )
    )
    if customer is None:
        raise HTTPException(status_code=404, detail="Customer not found")
    session = ConversationSession(
        business_id=business_id,
        customer_id=customer_id,
        channel=WEB_CHANNEL,
        status="active",
        last_activity_at=_utc_now(),
    )
    db.add(session)
    try:
        db.commit()
        db.refresh(session)
        return session
    except Exception:
        db.rollback()
        raise


def add_message(
    db: Session,
    session_id: int,
    sender: str,
    message: str,
) -> ConversationMessage:
    """Compatibility wrapper; new callers should pass the trusted business ID.

    .. deprecated::
        Legacy helper with no production callers. It resolves the
        business from the session row and accepts unvalidated event
        types. Use ``append_conversation_event`` (or
        ``append_conversation_event_in_transaction`` inside an existing
        transaction) instead.
    """
    session = db.get(ConversationSession, session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Conversation session not found")
    event_type = {
        "user": "user",
        "assistant": "assistant",
    }.get(sender, "legacy")
    event, _created = append_conversation_event(
        db,
        business_id=session.business_id,
        session_id=session_id,
        sender=sender,
        message=message,
        event_type=event_type,
    )
    return event


def create_summary(db: Session, session_id: int, summary: str) -> ConversationSummary:
    """Legacy summary writer; no production callers.

    .. deprecated::
        Conversation summaries are currently only manageable through the
        staff-facing ``/conversation-summaries`` API and are not consumed
        by the agent pipeline. Do not use this helper for new code.
    """
    if db.get(ConversationSession, session_id) is None:
        raise HTTPException(status_code=404, detail="Conversation session not found")
    record = ConversationSummary(session_id=session_id, summary=summary)
    db.add(record)
    try:
        db.commit()
        db.refresh(record)
        return record
    except Exception:
        db.rollback()
        raise


def end_session(db: Session, session_id: int, ended_at: datetime) -> ConversationSession:
    """Legacy session closer; no production callers.

    .. deprecated::
        Use ``close_conversation_session`` (or
        ``expire_conversation_session``), which atomically clears resume
        credentials and verification state.
    """
    session = db.get(ConversationSession, session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Conversation session not found")
    return close_conversation_session(
        db,
        business_id=session.business_id,
        session_id=session_id,
        now=ended_at,
    )
