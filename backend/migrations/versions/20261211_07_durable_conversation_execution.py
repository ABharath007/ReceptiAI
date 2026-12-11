"""Add durable conversation turn and tool-operation records.

Revision ID: 20261211_07
Revises: 20261210_06
"""

from alembic import op
import sqlalchemy as sa


revision = "20261211_07"
down_revision = "20261210_06"
branch_labels = None
depends_on = None


TURN_TABLE = "conversation_turns"
OPERATION_TABLE = "conversation_tool_operations"


def upgrade() -> None:
    bind = op.get_bind()
    existing_tables = set(sa.inspect(bind).get_table_names())
    collisions = existing_tables.intersection({TURN_TABLE, OPERATION_TABLE})
    if collisions:
        names = ", ".join(sorted(collisions))
        raise RuntimeError(
            f"Existing conversation execution table(s) found ({names}); "
            "revision 20261211_07 refuses to adopt them."
        )

    op.create_table(
        TURN_TABLE,
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("business_id", sa.Integer(), nullable=False),
        sa.Column("session_id", sa.Integer(), nullable=False),
        sa.Column("idempotency_key_hash", sa.String(length=64), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "status",
            sa.String(length=16),
            nullable=False,
            server_default="running",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "attempt_count",
            sa.Integer(),
            nullable=False,
            server_default="1",
        ),
        sa.Column(
            "fencing_token",
            sa.Integer(),
            nullable=False,
            server_default="1",
        ),
        sa.Column("failure_code", sa.String(length=64), nullable=True),
        sa.ForeignKeyConstraint(
            ["business_id", "session_id"],
            ["conversation_sessions.business_id", "conversation_sessions.id"],
            name="fk_conversation_turns_business_session",
        ),
        sa.UniqueConstraint(
            "session_id",
            "idempotency_key_hash",
            name="uq_conversation_turns_session_idempotency_hash",
        ),
        sa.UniqueConstraint(
            "business_id",
            "session_id",
            "id",
            name="uq_conversation_turns_business_session_id",
        ),
        sa.CheckConstraint(
            "status IN ('running', 'recoverable', 'completed', 'failed')",
            name="ck_conversation_turns_status",
        ),
        sa.CheckConstraint(
            "length(idempotency_key_hash) = 64",
            name="ck_conversation_turns_idempotency_hash_length",
        ),
        sa.CheckConstraint(
            "length(request_hash) = 64",
            name="ck_conversation_turns_request_hash_length",
        ),
        sa.CheckConstraint(
            "attempt_count >= 1",
            name="ck_conversation_turns_attempt_count_positive",
        ),
        sa.CheckConstraint(
            "fencing_token >= 1",
            name="ck_conversation_turns_fencing_token_positive",
        ),
        sa.CheckConstraint(
            "status NOT IN ('completed', 'failed') OR completed_at IS NOT NULL",
            name="ck_conversation_turns_terminal_timestamp",
        ),
    )
    op.create_index(
        "ix_conversation_turns_session_status",
        TURN_TABLE,
        ["session_id", "status"],
    )
    op.create_index(
        "ix_conversation_turns_status_lease_expires",
        TURN_TABLE,
        ["status", "lease_expires_at"],
    )

    op.create_table(
        OPERATION_TABLE,
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("business_id", sa.Integer(), nullable=False),
        sa.Column("session_id", sa.Integer(), nullable=False),
        sa.Column("turn_id", sa.String(length=36), nullable=False),
        sa.Column("operation_key", sa.String(length=128), nullable=False),
        sa.Column("tool_name", sa.String(length=100), nullable=False),
        sa.Column("argument_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "status",
            sa.String(length=16),
            nullable=False,
            server_default="pending",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("result_entity_type", sa.String(length=64), nullable=True),
        sa.Column("result_entity_id", sa.String(length=64), nullable=True),
        sa.ForeignKeyConstraint(
            ["business_id", "session_id", "turn_id"],
            [
                "conversation_turns.business_id",
                "conversation_turns.session_id",
                "conversation_turns.id",
            ],
            name="fk_conversation_tool_operations_turn_scope",
        ),
        sa.UniqueConstraint(
            "turn_id",
            "operation_key",
            name="uq_conversation_tool_operations_turn_key",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'running', 'succeeded', 'failed', 'uncertain')",
            name="ck_conversation_tool_operations_status",
        ),
        sa.CheckConstraint(
            "length(operation_key) > 0",
            name="ck_conversation_tool_operations_key_nonempty",
        ),
        sa.CheckConstraint(
            "length(tool_name) > 0",
            name="ck_conversation_tool_operations_tool_nonempty",
        ),
        sa.CheckConstraint(
            "length(argument_hash) = 64",
            name="ck_conversation_tool_operations_argument_hash_length",
        ),
        sa.CheckConstraint(
            "(result_entity_type IS NULL AND result_entity_id IS NULL) OR "
            "(result_entity_type IS NOT NULL AND result_entity_id IS NOT NULL)",
            name="ck_conversation_tool_operations_result_reference_pair",
        ),
        sa.CheckConstraint(
            "status NOT IN ('succeeded', 'failed') OR completed_at IS NOT NULL",
            name="ck_conversation_tool_operations_terminal_timestamp",
        ),
    )
    op.create_index(
        "ix_conversation_tool_operations_turn_status",
        OPERATION_TABLE,
        ["turn_id", "status"],
    )


def downgrade() -> None:
    op.drop_table(OPERATION_TABLE)
    op.drop_table(TURN_TABLE)
