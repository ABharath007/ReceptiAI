"""Add canonical business-operation identity and sanitized snapshots.

Revision ID: 20261214_10
Revises: 20261211_09
"""

from alembic import op
import sqlalchemy as sa


revision = "20261214_10"
down_revision = "20261211_09"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("conversation_tool_operations") as batch_op:
        batch_op.add_column(
            sa.Column("business_operation_key", sa.String(length=64), nullable=True)
        )
        batch_op.add_column(sa.Column("canonical_request", sa.JSON(), nullable=True))
        batch_op.add_column(sa.Column("result_snapshot", sa.JSON(), nullable=True))
        batch_op.add_column(sa.Column("tool_call_refs", sa.JSON(), nullable=True))
        batch_op.create_unique_constraint(
            "uq_conversation_tool_operations_turn_business_key",
            ["turn_id", "business_operation_key"],
        )
        batch_op.create_check_constraint(
            "ck_conversation_tool_operations_business_key_length",
            "business_operation_key IS NULL OR length(business_operation_key) = 64",
        )


def downgrade() -> None:
    with op.batch_alter_table("conversation_tool_operations") as batch_op:
        batch_op.drop_constraint(
            "ck_conversation_tool_operations_business_key_length",
            type_="check",
        )
        batch_op.drop_constraint(
            "uq_conversation_tool_operations_turn_business_key",
            type_="unique",
        )
        batch_op.drop_column("tool_call_refs")
        batch_op.drop_column("result_snapshot")
        batch_op.drop_column("canonical_request")
        batch_op.drop_column("business_operation_key")
