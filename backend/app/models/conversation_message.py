from sqlalchemy import (
    Column,
    Integer,
    String,
    ForeignKey,
    ForeignKeyConstraint,
    DateTime,
    Text,
    JSON,
    CheckConstraint,
    Index,
    UniqueConstraint,
)
from sqlalchemy.sql import func

from app.database.base import Base


class ConversationMessage(Base):
    __tablename__ = "conversation_messages"

    id = Column(Integer, primary_key=True, index=True)

    session_id = Column(
        Integer,
        ForeignKey("conversation_sessions.id"),
        nullable=False
    )

    sender = Column(
        String(50),
        nullable=False
    )

    message = Column(
        Text,
        nullable=False
    )

    # Nullable during the schema-only transition because the legacy
    # conversation service does not yet allocate per-session sequence values.
    sequence_no = Column(Integer, nullable=True)

    event_type = Column(
        String(32),
        nullable=False,
        default="legacy_message",
        server_default="legacy_message",
    )

    tool_calls = Column(JSON, nullable=True)
    event_data = Column(JSON, nullable=True)
    tool_call_id = Column(String(255), nullable=True)
    tool_name = Column(String(255), nullable=True)
    turn_id = Column(String(36), nullable=True)
    tool_operation_id = Column(String(36), nullable=True)
    idempotency_key = Column(String(255), nullable=True)
    provider_message_id = Column(String(255), nullable=True)

    created_at = Column(
        DateTime(timezone=True),
        server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "event_type IN ('user_message', 'assistant_message', 'tool_call', "
            "'tool_result', 'tool_error', 'legacy_message')",
            name="ck_conversation_messages_event_type",
        ),
        UniqueConstraint(
            "session_id",
            "sequence_no",
            name="uq_conversation_messages_session_sequence",
        ),
        UniqueConstraint(
            "session_id",
            "idempotency_key",
            name="uq_conversation_messages_session_idempotency",
        ),
        UniqueConstraint(
            "session_id",
            "provider_message_id",
            name="uq_conversation_messages_session_provider_id",
        ),
        ForeignKeyConstraint(
            ["session_id", "turn_id", "tool_operation_id"],
            [
                "conversation_tool_operations.session_id",
                "conversation_tool_operations.turn_id",
                "conversation_tool_operations.id",
            ],
            name="fk_conversation_messages_tool_operation_scope",
        ),
        Index(
            "ix_conversation_messages_session_turn",
            "session_id",
            "turn_id",
        ),
        Index(
            "ix_conversation_messages_tool_operation",
            "tool_operation_id",
        ),
    )
