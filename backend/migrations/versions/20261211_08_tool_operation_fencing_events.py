"""Add operation fencing metadata and event linkage.

Revision ID: 20261211_08
Revises: 20261211_07
"""

from alembic import op
import sqlalchemy as sa


revision = "20261211_08"
down_revision = "20261211_07"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("conversation_tool_operations") as batch_op:
        batch_op.add_column(sa.Column("tool_call_id", sa.String(length=255), nullable=True))
        batch_op.add_column(sa.Column("claim_fencing_token", sa.Integer(), nullable=True))
        batch_op.add_column(
            sa.Column(
                "attempt_count",
                sa.Integer(),
                nullable=False,
                server_default="0",
            )
        )
        batch_op.create_unique_constraint(
            "uq_conversation_tool_operations_turn_call_id",
            ["turn_id", "tool_call_id"],
        )
        batch_op.create_unique_constraint(
            "uq_conversation_tool_operations_session_turn_id",
            ["session_id", "turn_id", "id"],
        )
        batch_op.create_check_constraint(
            "ck_conversation_tool_operations_fencing_token_positive",
            "claim_fencing_token IS NULL OR claim_fencing_token >= 1",
        )
        batch_op.create_check_constraint(
            "ck_conversation_tool_operations_attempt_count_nonnegative",
            "attempt_count >= 0",
        )

    with op.batch_alter_table("conversation_messages") as batch_op:
        batch_op.add_column(sa.Column("tool_operation_id", sa.String(length=36), nullable=True))
        batch_op.create_foreign_key(
            "fk_conversation_messages_tool_operation_scope",
            "conversation_tool_operations",
            ["session_id", "turn_id", "tool_operation_id"],
            ["session_id", "turn_id", "id"],
        )

    op.create_index(
        "ix_conversation_messages_tool_operation",
        "conversation_messages",
        ["tool_operation_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_conversation_messages_tool_operation",
        table_name="conversation_messages",
    )
    with op.batch_alter_table("conversation_messages") as batch_op:
        batch_op.drop_constraint(
            "fk_conversation_messages_tool_operation_scope",
            type_="foreignkey",
        )
        batch_op.drop_column("tool_operation_id")

    with op.batch_alter_table("conversation_tool_operations") as batch_op:
        batch_op.drop_constraint(
            "ck_conversation_tool_operations_attempt_count_nonnegative",
            type_="check",
        )
        batch_op.drop_constraint(
            "ck_conversation_tool_operations_fencing_token_positive",
            type_="check",
        )
        batch_op.drop_constraint(
            "uq_conversation_tool_operations_session_turn_id",
            type_="unique",
        )
        batch_op.drop_constraint(
            "uq_conversation_tool_operations_turn_call_id",
            type_="unique",
        )
        batch_op.drop_column("attempt_count")
        batch_op.drop_column("claim_fencing_token")
        batch_op.drop_column("tool_call_id")
