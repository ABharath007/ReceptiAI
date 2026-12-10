from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    text,
)
from sqlalchemy.sql import func

from app.database.base import Base


class CustomerVerificationTransaction(Base):
    """Session-bound transaction for MSG91 Widget access-token verification."""

    __tablename__ = "customer_verification_transactions"

    transaction_id_hash = Column(String(64), primary_key=True)
    session_id = Column(Integer, nullable=False)
    business_id = Column(Integer, ForeignKey("businesses.id"), nullable=False)
    channel = Column(String(24), nullable=False)
    phone_hash = Column(String(64), nullable=False)
    status = Column(String(16), nullable=False, default="pending", server_default="pending")
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    expires_at = Column(DateTime(timezone=True), nullable=False)
    claimed_at = Column(DateTime(timezone=True), nullable=True)
    consumed_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        ForeignKeyConstraint(
            ["business_id", "session_id"],
            ["conversation_sessions.business_id", "conversation_sessions.id"],
            name="fk_customer_verification_transactions_business_session",
        ),
        CheckConstraint(
            "status IN ('pending', 'verifying', 'consumed', 'failed', 'expired', 'superseded')",
            name="ck_customer_verification_transactions_status",
        ),
        Index(
            "ix_customer_verification_transactions_session_created",
            "session_id",
            "created_at",
        ),
        Index(
            "ix_customer_verification_transactions_expiry",
            "status",
            "expires_at",
        ),
        Index(
            "ix_customer_verification_transactions_phone_created",
            "business_id",
            "channel",
            "phone_hash",
            "created_at",
        ),
        Index(
            "uq_customer_verification_transactions_pending_session",
            "session_id",
            unique=True,
            postgresql_where=text("status = 'pending'"),
            sqlite_where=text("status = 'pending'"),
        ),
    )
