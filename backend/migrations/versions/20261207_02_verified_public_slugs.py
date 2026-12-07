"""Assign public slugs only to verified businesses.

Revision ID: 20261207_02
Revises: 20261207_01
Create Date: 2026-12-07
"""

from alembic import op
import sqlalchemy as sa


revision = "20261207_02"
down_revision = "20261207_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if "public_slug" not in {
        column["name"] for column in sa.inspect(bind).get_columns("businesses")
    }:
        op.add_column(
            "businesses",
            sa.Column("public_slug", sa.String(length=120), nullable=True),
        )

    # Preserve live public identities for businesses already marked verified.
    # Pending businesses keep their old slug as an internal/provisional value.
    businesses = sa.table(
        "businesses",
        sa.column("verification_status", sa.String(length=50)),
        sa.column("slug", sa.String(length=120)),
        sa.column("public_slug", sa.String(length=120)),
    )
    bind.execute(
        businesses.update()
        .where(
            sa.func.upper(businesses.c.verification_status) == "VERIFIED",
            businesses.c.public_slug.is_(None),
        )
        .values(public_slug=businesses.c.slug)
    )

    if not any(
        index.get("name") == "uq_businesses_public_slug"
        for index in sa.inspect(bind).get_indexes("businesses")
    ):
        op.create_index(
            "uq_businesses_public_slug",
            "businesses",
            ["public_slug"],
            unique=True,
        )


def downgrade() -> None:
    bind = op.get_bind()
    if "businesses" not in sa.inspect(bind).get_table_names():
        return

    indexes = {
        index.get("name") for index in sa.inspect(bind).get_indexes("businesses")
    }
    if "uq_businesses_public_slug" in indexes:
        op.drop_index("uq_businesses_public_slug", table_name="businesses")
    columns = {
        column["name"] for column in sa.inspect(bind).get_columns("businesses")
    }
    if "public_slug" in columns:
        op.drop_column("businesses", "public_slug")
