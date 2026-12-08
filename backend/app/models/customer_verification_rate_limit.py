from sqlalchemy import Column, DateTime, ForeignKey, Integer, String

from app.database.base import Base


class CustomerVerificationRateLimit(Base):
    __tablename__ = "customer_verification_rate_limits"

    business_id = Column(Integer, ForeignKey("businesses.id"), primary_key=True)
    channel = Column(String(24), primary_key=True)
    phone_hash = Column(String(64), primary_key=True)
    window_started_at = Column(DateTime(timezone=True), nullable=False)
    send_count = Column(Integer, nullable=False, default=0)
    last_sent_at = Column(DateTime(timezone=True), nullable=True)
