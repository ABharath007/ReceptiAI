from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.sql import func

from app.database.base import Base


class CustomerVerificationChallenge(Base):
    __tablename__ = "customer_verification_challenges"

    id = Column(String(36), primary_key=True)
    session_id = Column(Integer, ForeignKey("conversation_sessions.id"), nullable=False)
    business_id = Column(Integer, ForeignKey("businesses.id"), nullable=False)
    channel = Column(String(24), nullable=False)
    phone_hash = Column(String(64), nullable=False)
    otp_hash = Column(String(64), nullable=False)
    attempts = Column(Integer, nullable=False, default=0)
    status = Column(String(16), nullable=False, default="pending")
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    expires_at = Column(DateTime(timezone=True), nullable=False)
    sent_at = Column(DateTime(timezone=True), nullable=True)
    consumed_at = Column(DateTime(timezone=True), nullable=True)
    locked_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_customer_verification_session_created", "session_id", "created_at"),
        Index("ix_customer_verification_phone_created", "business_id", "channel", "phone_hash", "created_at"),
    )
