from sqlalchemy import (
    CheckConstraint,
    Column,
    Integer,
    ForeignKey,
    DateTime,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
)
from sqlalchemy.sql import func

from app.database.base import Base


class ConversationSession(Base):
    __tablename__ = "conversation_sessions"

    id = Column(Integer, primary_key=True, index=True)

    business_id = Column(
        Integer,
        ForeignKey("businesses.id"),
        nullable=False
    )

    customer_id = Column(
        Integer,
        ForeignKey("customers.id"),
        nullable=True,
    )

    channel = Column(
        String(24),
        nullable=False,
        default="web",
        server_default="web",
    )

    status = Column(
        String(24),
        nullable=False,
        default="active",
        server_default="active",
    )

    access_token_hash = Column(String(64), nullable=True)
    channel_identity_hash = Column(String(64), nullable=True)
    active_identity_hash = Column(String(64), nullable=True)

    started_at = Column(
        DateTime(timezone=True),
        server_default=func.now()
    )

    ended_at = Column(
        DateTime(timezone=True)
    )

    last_activity_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    expires_at = Column(DateTime(timezone=True), nullable=True)
    customer_verified_at = Column(DateTime(timezone=True), nullable=True)
    verified_phone_hash = Column(String(64), nullable=True)

    __table_args__ = (
        ForeignKeyConstraint(
            ["business_id", "customer_id"],
            ["customers.business_id", "customers.id"],
            name="fk_conversation_sessions_business_customer",
        ),
        UniqueConstraint(
            "business_id",
            "channel",
            "access_token_hash",
            name="uq_conversation_sessions_access_token",
        ),
        UniqueConstraint(
            "business_id",
            "channel",
            "active_identity_hash",
            name="uq_conversation_sessions_active_identity",
        ),
        UniqueConstraint(
            "business_id",
            "id",
            name="uq_conversation_sessions_business_id_id",
        ),
        Index(
            "ix_conversation_sessions_business_status",
            "business_id",
            "status",
        ),
        Index(
            "ix_conversation_sessions_channel_identity",
            "business_id",
            "channel",
            "channel_identity_hash",
        ),
        CheckConstraint(
            "status IN ('active', 'closed', 'expired')",
            name="ck_conversation_sessions_status",
        ),
        CheckConstraint(
            "status = 'active' OR "
            "(access_token_hash IS NULL AND active_identity_hash IS NULL)",
            name="ck_conversation_sessions_closed_credentials_cleared",
        ),
    )
