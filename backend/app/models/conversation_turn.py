from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.sql import func

from app.database.base import Base


class ConversationTurn(Base):
    __tablename__ = "conversation_turns"

    id = Column(String(36), primary_key=True)
    business_id = Column(Integer, nullable=False)
    session_id = Column(Integer, nullable=False)
    idempotency_key_hash = Column(String(64), nullable=False)
    request_hash = Column(String(64), nullable=False)
    status = Column(
        String(16),
        nullable=False,
        default="running",
        server_default="running",
    )
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
    completed_at = Column(DateTime(timezone=True), nullable=True)
    heartbeat_at = Column(DateTime(timezone=True), nullable=True)
    lease_expires_at = Column(DateTime(timezone=True), nullable=True)
    attempt_count = Column(Integer, nullable=False, default=1, server_default="1")
    fencing_token = Column(Integer, nullable=False, default=1, server_default="1")
    failure_code = Column(String(64), nullable=True)

    __table_args__ = (
        ForeignKeyConstraint(
            ["business_id", "session_id"],
            ["conversation_sessions.business_id", "conversation_sessions.id"],
            name="fk_conversation_turns_business_session",
        ),
        UniqueConstraint(
            "session_id",
            "idempotency_key_hash",
            name="uq_conversation_turns_session_idempotency_hash",
        ),
        UniqueConstraint(
            "business_id",
            "session_id",
            "id",
            name="uq_conversation_turns_business_session_id",
        ),
        CheckConstraint(
            "status IN ('running', 'recoverable', 'completed', 'failed')",
            name="ck_conversation_turns_status",
        ),
        CheckConstraint(
            "length(idempotency_key_hash) = 64",
            name="ck_conversation_turns_idempotency_hash_length",
        ),
        CheckConstraint(
            "length(request_hash) = 64",
            name="ck_conversation_turns_request_hash_length",
        ),
        CheckConstraint(
            "attempt_count >= 1",
            name="ck_conversation_turns_attempt_count_positive",
        ),
        CheckConstraint(
            "fencing_token >= 1",
            name="ck_conversation_turns_fencing_token_positive",
        ),
        CheckConstraint(
            "status NOT IN ('completed', 'failed') OR completed_at IS NOT NULL",
            name="ck_conversation_turns_terminal_timestamp",
        ),
        Index(
            "ix_conversation_turns_session_status",
            "session_id",
            "status",
        ),
        Index(
            "ix_conversation_turns_status_lease_expires",
            "status",
            "lease_expires_at",
        ),
    )
