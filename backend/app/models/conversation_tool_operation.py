from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    JSON,
    String,
    UniqueConstraint,
)
from sqlalchemy.sql import func

from app.database.base import Base


class ConversationToolOperation(Base):
    __tablename__ = "conversation_tool_operations"

    id = Column(String(36), primary_key=True)
    business_id = Column(Integer, nullable=False)
    session_id = Column(Integer, nullable=False)
    turn_id = Column(String(36), nullable=False)
    operation_key = Column(String(128), nullable=False)
    tool_call_id = Column(String(255), nullable=True)
    tool_name = Column(String(100), nullable=False)
    argument_hash = Column(String(64), nullable=False)
    claim_fencing_token = Column(Integer, nullable=True)
    attempt_count = Column(Integer, nullable=False, default=0, server_default="0")
    status = Column(
        String(16),
        nullable=False,
        default="pending",
        server_default="pending",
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
    error_code = Column(String(64), nullable=True)
    result_entity_type = Column(String(64), nullable=True)
    result_entity_id = Column(String(64), nullable=True)
    business_operation_key = Column(String(64), nullable=True)
    canonical_request = Column(JSON, nullable=True)
    result_snapshot = Column(JSON, nullable=True)
    tool_call_refs = Column(JSON, nullable=True)

    __table_args__ = (
        ForeignKeyConstraint(
            ["business_id", "session_id", "turn_id"],
            [
                "conversation_turns.business_id",
                "conversation_turns.session_id",
                "conversation_turns.id",
            ],
            name="fk_conversation_tool_operations_turn_scope",
        ),
        UniqueConstraint(
            "turn_id",
            "operation_key",
            name="uq_conversation_tool_operations_turn_key",
        ),
        UniqueConstraint(
            "turn_id",
            "tool_call_id",
            name="uq_conversation_tool_operations_turn_call_id",
        ),
        UniqueConstraint(
            "session_id",
            "turn_id",
            "id",
            name="uq_conversation_tool_operations_session_turn_id",
        ),
        UniqueConstraint(
            "turn_id",
            "business_operation_key",
            name="uq_conversation_tool_operations_turn_business_key",
        ),
        CheckConstraint(
            "status IN ('pending', 'running', 'succeeded', 'failed', 'uncertain')",
            name="ck_conversation_tool_operations_status",
        ),
        CheckConstraint(
            "length(operation_key) > 0",
            name="ck_conversation_tool_operations_key_nonempty",
        ),
        CheckConstraint(
            "length(tool_name) > 0",
            name="ck_conversation_tool_operations_tool_nonempty",
        ),
        CheckConstraint(
            "length(argument_hash) = 64",
            name="ck_conversation_tool_operations_argument_hash_length",
        ),
        CheckConstraint(
            "business_operation_key IS NULL OR length(business_operation_key) = 64",
            name="ck_conversation_tool_operations_business_key_length",
        ),
        CheckConstraint(
            "claim_fencing_token IS NULL OR claim_fencing_token >= 1",
            name="ck_conversation_tool_operations_fencing_token_positive",
        ),
        CheckConstraint(
            "attempt_count >= 0",
            name="ck_conversation_tool_operations_attempt_count_nonnegative",
        ),
        CheckConstraint(
            "(result_entity_type IS NULL AND result_entity_id IS NULL) OR "
            "(result_entity_type IS NOT NULL AND result_entity_id IS NOT NULL)",
            name="ck_conversation_tool_operations_result_reference_pair",
        ),
        CheckConstraint(
            "status NOT IN ('succeeded', 'failed') OR completed_at IS NOT NULL",
            name="ck_conversation_tool_operations_terminal_timestamp",
        ),
        Index(
            "ix_conversation_tool_operations_turn_status",
            "turn_id",
            "status",
        ),
    )
