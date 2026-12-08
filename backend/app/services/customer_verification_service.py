"""Provider-neutral, session-bound customer OTP verification.

No real delivery adapter is configured in this project yet. The default
adapter deliberately fails closed; tests inject MockOtpDelivery.
"""

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import os
import re
import secrets
import uuid

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.models.conversation_session import ConversationSession
from app.models.customer import Customer
from app.models.customer_verification_challenge import CustomerVerificationChallenge
from app.models.customer_verification_rate_limit import CustomerVerificationRateLimit


OTP_UNAVAILABLE = "Customer verification is temporarily unavailable."
GENERIC_OTP_MESSAGE = "If verification can be completed for this request, instructions will be sent."


class OtpDeliveryUnavailable(Exception):
    pass


class OtpDelivery:
    def send(self, *, phone: str, code: str, business_id: int, channel: str) -> None:
        raise NotImplementedError


class UnavailableOtpDelivery(OtpDelivery):
    def send(self, *, phone: str, code: str, business_id: int, channel: str) -> None:
        raise OtpDeliveryUnavailable


class MockOtpDelivery(OtpDelivery):
    """Test adapter. Only test code may inspect ``sent``."""

    def __init__(self):
        self.sent = []

    def send(self, *, phone: str, code: str, business_id: int, channel: str) -> None:
        self.sent.append((phone, code, business_id, channel))


def _secret(secret: str | None = None) -> bytes:
    value = secret if secret is not None else os.getenv("OTP_HASH_SECRET")
    if not value or len(value.encode("utf-8")) < 32:
        raise HTTPException(status_code=503, detail=OTP_UNAVAILABLE)
    return value.encode("utf-8")


def _int_setting(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        raise HTTPException(status_code=503, detail=OTP_UNAVAILABLE) from None
    if not minimum <= value <= maximum:
        raise HTTPException(status_code=503, detail=OTP_UNAVAILABLE)
    return value


def _digest(secret: bytes, purpose: str, value: str) -> str:
    return hmac.new(secret, f"receptiai:{purpose}:v1:{value}".encode(), hashlib.sha256).hexdigest()


def verified_phone_digest(business_id: int, channel: str, phone: str, *, secret: str | None = None) -> str:
    key = _secret(secret)
    normalized = normalize_phone(phone)
    return _digest(key, f"phone:{business_id}:{channel}", normalized)


def normalize_phone(phone: str) -> str:
    if not isinstance(phone, str):
        raise HTTPException(status_code=422, detail="Invalid phone number.")
    compact = re.sub(r"[\s().-]", "", phone)
    if not re.fullmatch(r"\+[1-9]\d{7,14}", compact):
        raise HTTPException(status_code=422, detail="Phone number must use international format.")
    return compact


def _active_session(db: Session, *, business_id: int, session_id: int, channel: str, now: datetime):
    session = db.scalar(
        select(ConversationSession)
        .where(
            ConversationSession.id == session_id,
            ConversationSession.business_id == business_id,
            ConversationSession.channel == channel,
            ConversationSession.status == "active",
            ConversationSession.expires_at > now,
        )
        .with_for_update()
    )
    if session is None:
        raise HTTPException(status_code=404, detail="Conversation verification unavailable.")
    return session


def _utc_db_time(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _reserve_send_rate(
    db: Session,
    *,
    business_id: int,
    channel: str,
    phone_hash: str,
    now: datetime,
    cooldown_seconds: int,
    max_sends: int,
) -> bool:
    """Atomically reserve a per-business/channel/phone send slot."""
    for _attempt in range(3):
        try:
            limit = db.scalar(select(CustomerVerificationRateLimit).where(
                CustomerVerificationRateLimit.business_id == business_id,
                CustomerVerificationRateLimit.channel == channel,
                CustomerVerificationRateLimit.phone_hash == phone_hash,
            ).with_for_update())
            if limit is None:
                limit = CustomerVerificationRateLimit(
                    business_id=business_id,
                    channel=channel,
                    phone_hash=phone_hash,
                    window_started_at=now,
                    send_count=0,
                )
                db.add(limit)
                db.flush()
            window_started = _utc_db_time(limit.window_started_at)
            last_sent = _utc_db_time(limit.last_sent_at)
            if window_started is None or now >= window_started + timedelta(hours=1):
                limit.window_started_at = now
                limit.send_count = 0
                last_sent = None
            if limit.send_count >= max_sends or (
                last_sent is not None
                and now < last_sent + timedelta(seconds=cooldown_seconds)
            ):
                db.rollback()
                return False
            limit.send_count += 1
            limit.last_sent_at = now
            db.commit()
            return True
        except IntegrityError:
            db.rollback()
            # A concurrent first request inserted the identity row. Retry and
            # serialize against that row on PostgreSQL/MySQL.
            continue
        except OperationalError as exc:
            db.rollback()
            if "locked" not in str(exc.orig).casefold() or _attempt == 2:
                raise
    raise HTTPException(status_code=503, detail=OTP_UNAVAILABLE)


def request_customer_otp(
    db: Session,
    *,
    business_id: int,
    session_id: int,
    channel: str,
    phone: str,
    delivery: OtpDelivery | None = None,
    secret: str | None = None,
    now: datetime | None = None,
) -> str:
    """Send a challenge without checking whether the phone is a customer.

    The caller must first authorize the session via its bearer credential.
    Returns a generic status message and never the OTP.
    """
    provider = delivery or UnavailableOtpDelivery()
    if isinstance(provider, UnavailableOtpDelivery):
        raise HTTPException(status_code=503, detail=OTP_UNAVAILABLE)
    key = _secret(secret)
    normalized = normalize_phone(phone)
    instant = now or datetime.now(timezone.utc)
    ttl = _int_setting("OTP_TTL_SECONDS", 300, 60, 600)
    cooldown = _int_setting("OTP_RESEND_COOLDOWN_SECONDS", 60, 1, 3600)
    max_sends = _int_setting("OTP_MAX_SENDS_PER_HOUR", 5, 1, 20)
    phone_hash = _digest(key, f"phone:{business_id}:{channel}", normalized)

    try:
        session = _active_session(db, business_id=business_id, session_id=session_id, channel=channel, now=instant)
        if session.customer_verified_at is not None and session.verified_phone_hash != phone_hash:
            db.rollback()
            return GENERIC_OTP_MESSAGE
        if not _reserve_send_rate(
            db,
            business_id=business_id,
            channel=channel,
            phone_hash=phone_hash,
            now=instant,
            cooldown_seconds=cooldown,
            max_sends=max_sends,
        ):
            return GENERIC_OTP_MESSAGE
        db.execute(update(CustomerVerificationChallenge).where(
            CustomerVerificationChallenge.session_id == session_id,
            CustomerVerificationChallenge.status == "pending",
        ).values(status="superseded"))

        code = f"{secrets.randbelow(1_000_000):06d}"
        challenge = CustomerVerificationChallenge(
            id=str(uuid.uuid4()), session_id=session_id, business_id=business_id,
            channel=channel, phone_hash=phone_hash,
            otp_hash=_digest(key, "otp", f"{session_id}:{phone_hash}:{code}"),
            attempts=0, status="pending", created_at=instant,
            expires_at=instant + timedelta(seconds=ttl),
        )
        db.add(challenge)
        db.commit()
        try:
            provider.send(phone=normalized, code=code, business_id=business_id, channel=channel)
        except Exception:
            db.execute(update(CustomerVerificationChallenge).where(
                CustomerVerificationChallenge.id == challenge.id,
                CustomerVerificationChallenge.status == "pending",
            ).values(status="failed"))
            db.commit()
            raise HTTPException(status_code=503, detail=OTP_UNAVAILABLE)
        db.execute(update(CustomerVerificationChallenge).where(
            CustomerVerificationChallenge.id == challenge.id,
            CustomerVerificationChallenge.status == "pending",
        ).values(sent_at=instant))
        db.commit()
        return GENERIC_OTP_MESSAGE
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise


def verify_customer_otp(
    db: Session,
    *,
    business_id: int,
    session_id: int,
    channel: str,
    phone: str,
    code: str,
    secret: str | None = None,
    now: datetime | None = None,
) -> bool:
    """Consume one valid challenge and bind verified identity to its session."""
    key = _secret(secret)
    normalized = normalize_phone(phone)
    instant = now or datetime.now(timezone.utc)
    max_attempts = _int_setting("OTP_MAX_ATTEMPTS", 5, 1, 10)
    phone_hash = _digest(key, f"phone:{business_id}:{channel}", normalized)
    if not isinstance(code, str) or not re.fullmatch(r"\d{6}", code):
        raise HTTPException(status_code=400, detail="Verification failed.")
    try:
        session = _active_session(db, business_id=business_id, session_id=session_id, channel=channel, now=instant)
        challenge = db.scalar(select(CustomerVerificationChallenge).where(
            CustomerVerificationChallenge.session_id == session_id,
            CustomerVerificationChallenge.business_id == business_id,
            CustomerVerificationChallenge.channel == channel,
            CustomerVerificationChallenge.phone_hash == phone_hash,
            CustomerVerificationChallenge.status == "pending",
            CustomerVerificationChallenge.sent_at.is_not(None),
            CustomerVerificationChallenge.expires_at > instant,
        ).order_by(CustomerVerificationChallenge.created_at.desc()).limit(1).with_for_update())
        if challenge is None or challenge.attempts >= max_attempts:
            db.rollback()
            raise HTTPException(status_code=400, detail="Verification failed.")
        if session.customer_verified_at is not None and session.verified_phone_hash != phone_hash:
            db.rollback()
            raise HTTPException(status_code=400, detail="Verification failed.")
        candidate = _digest(key, "otp", f"{session_id}:{phone_hash}:{code}")
        if not hmac.compare_digest(candidate, challenge.otp_hash):
            challenge.attempts += 1
            if challenge.attempts >= max_attempts:
                challenge.status = "locked"
                challenge.locked_at = instant
            db.commit()
            raise HTTPException(status_code=400, detail="Verification failed.")

        claimed = db.execute(update(CustomerVerificationChallenge).where(
            CustomerVerificationChallenge.id == challenge.id,
            CustomerVerificationChallenge.status == "pending",
            CustomerVerificationChallenge.consumed_at.is_(None),
            CustomerVerificationChallenge.expires_at > instant,
            CustomerVerificationChallenge.attempts < max_attempts,
        ).values(status="consumed", consumed_at=instant).execution_options(synchronize_session=False))
        if claimed.rowcount != 1:
            db.rollback()
            raise HTTPException(status_code=400, detail="Verification failed.")
        customer = db.scalar(select(Customer).where(
            Customer.business_id == business_id,
            Customer.phone == normalized,
        ))
        if session.customer_id is not None and (customer is None or customer.id != session.customer_id):
            db.rollback()
            raise HTTPException(status_code=400, detail="Verification failed.")
        db.execute(update(CustomerVerificationChallenge).where(
            CustomerVerificationChallenge.session_id == session_id,
            CustomerVerificationChallenge.status == "pending",
            CustomerVerificationChallenge.id != challenge.id,
        ).values(status="superseded"))
        session.customer_id = customer.id if customer else None
        session.customer_verified_at = instant
        session.verified_phone_hash = phone_hash
        session.last_activity_at = instant
        db.commit()
        return True
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise
