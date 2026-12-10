"""Add tenant-scoped persistent customer memory.

Revision ID: 20261210_06
Revises: 20261209_05
"""

from alembic import op
import sqlalchemy as sa


revision = "20261210_06"
down_revision = "20261209_05"
branch_labels = None
depends_on = None


TABLE_NAME = "customer_memories"
INDEX_NAME = "ix_customer_memories_business_updated"
UNIQUE_NAME = "uq_customer_memories_business_customer"
COMPOSITE_FK_NAME = "fk_customer_memories_business_customer"


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if TABLE_NAME in inspector.get_table_names():
        raise RuntimeError(
            "Existing customer_memories table found; revision 20261210_06 "
            "refuses to adopt it."
        )

    op.create_table(
        TABLE_NAME,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "business_id",
            sa.Integer(),
            sa.ForeignKey(
                "businesses.id",
                name="fk_customer_memories_business",
            ),
            nullable=False,
        ),
        sa.Column(
            "customer_id",
            sa.Integer(),
            sa.ForeignKey(
                "customers.id",
                name="fk_customer_memories_customer",
            ),
            nullable=False,
        ),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column(
            "preferences",
            sa.JSON(),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
        sa.Column(
            "through_sequence_no",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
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
        sa.ForeignKeyConstraint(
            ["business_id", "customer_id"],
            ["customers.business_id", "customers.id"],
            name=COMPOSITE_FK_NAME,
        ),
        sa.UniqueConstraint(
            "business_id",
            "customer_id",
            name=UNIQUE_NAME,
        ),
        sa.CheckConstraint(
            "through_sequence_no >= 0",
            name="ck_customer_memories_sequence_nonnegative",
        ),
        sa.CheckConstraint(
            "version > 0",
            name="ck_customer_memories_version_positive",
        ),
    )
    op.create_index(
        INDEX_NAME,
        TABLE_NAME,
        ["business_id", "updated_at"],
    )


def downgrade() -> None:
    if TABLE_NAME in sa.inspect(op.get_bind()).get_table_names():
        op.drop_table(TABLE_NAME)
