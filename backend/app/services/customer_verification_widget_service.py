"""Session-bound transactions for browser-driven MSG91 OTP Widget checks.

This module intentionally does not change the legacy local-code OTP service.
"""

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import secrets

from fastapi import HTTPException
from sqlalchemy import case, or_, select, update
from sqlalchemy.orm import Session

from app.config import ConfigurationError
from app.models.conversation_session import ConversationSession
from app.models.customer import Customer
from app.models.customer_verification_transaction import CustomerVerificationTransaction
from app.services.customer_verification_service import (
    OTP_UNAVAILABLE,
    _active_session,
    _int_setting,
    _reserve_send_rate,
    _utc_db_time,
    normalize_phone,
    verified_phone_digest,
)
from app.services.msg91_client import (
    Msg91Client,
    Msg91ProviderError,
    Msg91VerificationRejected,
)


WIDGET_VERIFICATION_FAILED = "Customer verification could not be completed."
WIDGET_VERIFICATION_UNAVAILABLE = "Customer verification is temporarily unavailable."


def _transaction_digest(transaction_id: str) -> str:
    return hashlib.sha256(transaction_id.encode("utf-8")).hexdigest()


def _configured_client(client: Msg91Client | None) -> Msg91Client:
    if client is not None:
        return client
    try:
        return Msg91Client()
    except ConfigurationError:
        raise HTTPException(status_code=503, detail=OTP_UNAVAILABLE) from None


def _assert_phone_can_be_verified(session: ConversationSession, phone_hash: str) -> None:
    if (
        session.customer_verified_at is not None
        and session.verified_phone_hash != phone_hash
    ):
        raise HTTPException(status_code=400, detail=WIDGET_VERIFICATION_FAILED)


def start_widget_verification(
    db: Session,
    *,
    business_id: int,
    session_id: int,
    channel: str,
    phone: str,
    secret: str | None = None,
    client: Msg91Client | None = None,
    now: datetime | None = None,
) -> tuple[str, datetime]:
    """Reserve a local transaction before the browser starts the MSG91 Widget."""
    _configured_client(client)  # Fail before allocating a transaction if config is absent.
    normalized = normalize_phone(phone)
    instant = now or datetime.now(timezone.utc)
    ttl = _int_setting("OTP_TTL_SECONDS", 300, 60, 600)
    phone_hash = verified_phone_digest(business_id, channel, normalized, secret=secret)

    try:
        session = _active_session(
            db,
            business_id=business_id,
            session_id=session_id,
            channel=channel,
            now=instant,
        )
        _assert_phone_can_be_verified(session, phone_hash)

        # This existing quota governs backend transaction starts. With the
        # browser talking directly to MSG91, it cannot meter each SMS resend.
        permitted = _reserve_send_rate(
            db,
            business_id=business_id,
            channel=channel,
            phone_hash=phone_hash,
            now=instant,
            cooldown_seconds=_int_setting("OTP_RESEND_COOLDOWN_SECONDS", 60, 1, 3600),
            max_sends=_int_setting("OTP_MAX_SENDS_PER_HOUR", 5, 1, 20),
        )
        if not permitted:
            raise HTTPException(status_code=429, detail=WIDGET_VERIFICATION_FAILED)

        # The rate-limit helper commits its own reservation, so reacquire and
        # revalidate the session before replacing/inserting transactions.
        session = _active_session(
            db,
            business_id=business_id,
            session_id=session_id,
            channel=channel,
            now=instant,
        )
        _assert_phone_can_be_verified(session, phone_hash)

        db.execute(
            update(CustomerVerificationTransaction)
            .where(
                CustomerVerificationTransaction.session_id == session_id,
                CustomerVerificationTransaction.business_id == business_id,
                CustomerVerificationTransaction.channel == channel,
                CustomerVerificationTransaction.status == "pending",
            )
            .values(status="superseded")
            .execution_options(synchronize_session=False)
        )

        opaque_id = secrets.token_urlsafe(32)
        expires_at = instant + timedelta(seconds=ttl)
        transaction = CustomerVerificationTransaction(
            transaction_id_hash=_transaction_digest(opaque_id),
            session_id=session_id,
            business_id=business_id,
            channel=channel,
            phone_hash=phone_hash,
            status="pending",
            created_at=instant,
            expires_at=expires_at,
        )
        db.add(transaction)
        db.commit()
        return opaque_id, expires_at
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise


def _mark_claimed_transaction_terminal(
    db: Session,
    *,
    transaction_id_hash: str,
    now: datetime,
    state: str = "failed",
) -> None:
    """Terminalize a claimed transaction; never transition it back to pending."""
    final_state = "expired" if state == "expired" else state
    try:
        db.execute(
            update(CustomerVerificationTransaction)
            .where(
                CustomerVerificationTransaction.transaction_id_hash == transaction_id_hash,
                CustomerVerificationTransaction.status == "verifying",
            )
            .values(
                status=case(
                    (CustomerVerificationTransaction.expires_at <= now, "expired"),
                    else_=final_state,
                )
            )
            .execution_options(synchronize_session=False)
        )
        db.commit()
    except Exception:
        # If persistence is unavailable, the already-committed verifying state
        # is still unusable and expires through the normal expiry predicate.
        db.rollback()


def complete_widget_verification(
    db: Session,
    *,
    business_id: int,
    session_id: int,
    channel: str,
    transaction_id: str,
    access_token: str,
    client: Msg91Client | None = None,
    secret: str | None = None,
    now: datetime | None = None,
) -> bool:
    """Validate one Widget token and atomically bind its identity to the session."""
    provider = _configured_client(client)
    if not isinstance(transaction_id, str) or not transaction_id.strip():
        raise HTTPException(status_code=400, detail=WIDGET_VERIFICATION_FAILED)
    if not isinstance(access_token, str) or not access_token.strip():
        raise HTTPException(status_code=400, detail=WIDGET_VERIFICATION_FAILED)

    instant = now or datetime.now(timezone.utc)
    transaction_id_hash = _transaction_digest(transaction_id)

    try:
        # Lock the session first, matching the start/finalization lock order.
        _active_session(
            db,
            business_id=business_id,
            session_id=session_id,
            channel=channel,
            now=instant,
        )
        transaction = db.scalar(
            select(CustomerVerificationTransaction)
            .where(
                CustomerVerificationTransaction.transaction_id_hash == transaction_id_hash,
                CustomerVerificationTransaction.session_id == session_id,
                CustomerVerificationTransaction.business_id == business_id,
                CustomerVerificationTransaction.channel == channel,
            )
            .with_for_update()
        )
        if transaction is None:
            db.rollback()
            raise HTTPException(status_code=400, detail=WIDGET_VERIFICATION_FAILED)
        expires_at = _utc_db_time(transaction.expires_at)
        if transaction.status in {"pending", "verifying"} and (
            expires_at is None or expires_at <= instant
        ):
            transaction.status = "expired"
            db.commit()
            raise HTTPException(status_code=400, detail=WIDGET_VERIFICATION_FAILED)
        if transaction.status != "pending":
            db.rollback()
            raise HTTPException(status_code=400, detail=WIDGET_VERIFICATION_FAILED)

        phone_hash = transaction.phone_hash
        claimed = db.execute(
            update(CustomerVerificationTransaction)
            .where(
                CustomerVerificationTransaction.transaction_id_hash == transaction_id_hash,
                CustomerVerificationTransaction.session_id == session_id,
                CustomerVerificationTransaction.business_id == business_id,
                CustomerVerificationTransaction.channel == channel,
                CustomerVerificationTransaction.status == "pending",
                CustomerVerificationTransaction.expires_at > instant,
            )
            .values(status="verifying", claimed_at=instant)
            .execution_options(synchronize_session=False)
        )
        if claimed.rowcount != 1:
            db.rollback()
            raise HTTPException(status_code=400, detail=WIDGET_VERIFICATION_FAILED)
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise

    try:
        verified_phone = normalize_phone(provider.verify_access_token(access_token))
    except Msg91VerificationRejected:
        _mark_claimed_transaction_terminal(
            db,
            transaction_id_hash=transaction_id_hash,
            now=now or datetime.now(timezone.utc),
        )
        raise HTTPException(status_code=400, detail=WIDGET_VERIFICATION_FAILED) from None
    except Msg91ProviderError:
        _mark_claimed_transaction_terminal(
            db,
            transaction_id_hash=transaction_id_hash,
            now=now or datetime.now(timezone.utc),
        )
        raise HTTPException(status_code=503, detail=WIDGET_VERIFICATION_UNAVAILABLE) from None
    except Exception:
        _mark_claimed_transaction_terminal(
            db,
            transaction_id_hash=transaction_id_hash,
            now=now or datetime.now(timezone.utc),
        )
        raise HTTPException(status_code=503, detail=WIDGET_VERIFICATION_UNAVAILABLE) from None

    completed_at = now or datetime.now(timezone.utc)
    try:
        verified_hash = verified_phone_digest(
            business_id, channel, verified_phone, secret=secret
        )
        if not hmac.compare_digest(verified_hash, phone_hash):
            _mark_claimed_transaction_terminal(
                db, transaction_id_hash=transaction_id_hash, now=completed_at
            )
            raise HTTPException(status_code=400, detail=WIDGET_VERIFICATION_FAILED)

        customer = db.scalar(
            select(Customer).where(
                Customer.business_id == business_id,
                Customer.phone == verified_phone,
            )
        )
        customer_id = customer.id if customer is not None else None
        customer_binding = (
            ConversationSession.customer_id.is_(None)
            if customer_id is None
            else or_(
                ConversationSession.customer_id.is_(None),
                ConversationSession.customer_id == customer_id,
            )
        )

        # This conditional UPDATE is the database-level guard against two
        # different transactions binding different phones to this session.
        # PostgreSQL serializes concurrent row updates and rechecks this
        # predicate against the winning committed phone hash.
        session_result = db.execute(
            update(ConversationSession)
            .where(
                ConversationSession.id == session_id,
                ConversationSession.business_id == business_id,
                ConversationSession.channel == channel,
                ConversationSession.status == "active",
                ConversationSession.expires_at > completed_at,
                or_(
                    ConversationSession.customer_verified_at.is_(None),
                    ConversationSession.verified_phone_hash == phone_hash,
                ),
                customer_binding,
            )
            .values(
                customer_id=case(
                    (ConversationSession.customer_id.is_(None), customer_id),
                    else_=ConversationSession.customer_id,
                ),
                customer_verified_at=completed_at,
                verified_phone_hash=phone_hash,
                last_activity_at=completed_at,
            )
            .execution_options(synchronize_session=False)
        )
        if session_result.rowcount != 1:
            db.rollback()
            _mark_claimed_transaction_terminal(
                db, transaction_id_hash=transaction_id_hash, now=completed_at
            )
            raise HTTPException(status_code=400, detail=WIDGET_VERIFICATION_FAILED)

        consumed = db.execute(
            update(CustomerVerificationTransaction)
            .where(
                CustomerVerificationTransaction.transaction_id_hash == transaction_id_hash,
                CustomerVerificationTransaction.session_id == session_id,
                CustomerVerificationTransaction.business_id == business_id,
                CustomerVerificationTransaction.channel == channel,
                CustomerVerificationTransaction.status == "verifying",
                CustomerVerificationTransaction.expires_at > completed_at,
            )
            .values(status="consumed", consumed_at=completed_at)
            .execution_options(synchronize_session=False)
        )
        if consumed.rowcount != 1:
            db.rollback()
            _mark_claimed_transaction_terminal(
                db, transaction_id_hash=transaction_id_hash, now=completed_at
            )
            raise HTTPException(status_code=400, detail=WIDGET_VERIFICATION_FAILED)

        db.commit()
        return True
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        _mark_claimed_transaction_terminal(
            db,
            transaction_id_hash=transaction_id_hash,
            now=now or datetime.now(timezone.utc),
        )
        raise HTTPException(status_code=503, detail=WIDGET_VERIFICATION_UNAVAILABLE) from None
