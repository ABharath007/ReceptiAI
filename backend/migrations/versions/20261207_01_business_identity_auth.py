"""Add public business slugs and user-business membership.

Revision ID: 20261207_01
Revises:
Create Date: 2026-12-07
"""

import re
import unicodedata

from alembic import op
import sqlalchemy as sa


revision = "20261207_01"
down_revision = None
branch_labels = None
depends_on = None


def _slug_base(name: str) -> str:
    value = unicodedata.normalize("NFKD", name or "business")
    value = value.encode("ascii", "ignore").decode("ascii")
    value = re.sub(r"[^a-zA-Z0-9]+", "-", value).lower().strip("-")
    return (value or "business")[:100].rstrip("-") or "business"


def _table_names(bind) -> set[str]:
    return set(sa.inspect(bind).get_table_names())


def _create_auth_tables_if_missing(bind) -> None:
    tables = _table_names(bind)
    if "users" not in tables:
        op.create_table(
            "users",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("email", sa.String(length=254), nullable=False),
            sa.Column("password_hash", sa.String(length=255), nullable=False),
            sa.Column("is_active", sa.Boolean(), server_default=sa.true(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        )
        op.create_index("uq_users_email", "users", ["email"], unique=True)

    if "business_memberships" not in _table_names(bind):
        op.create_table(
            "business_memberships",
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("business_id", sa.Integer(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["business_id"], ["businesses.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("user_id", "business_id", name="pk_business_memberships"),
        )


def _add_and_backfill_slugs(bind) -> None:
    inspector = sa.inspect(bind)
    if "businesses" not in inspector.get_table_names():
        raise RuntimeError(
            "The businesses table must exist before applying this migration. "
            "For a new database, initialize the existing application schema first."
        )

    columns = {column["name"] for column in inspector.get_columns("businesses")}
    if "slug" not in columns:
        op.add_column("businesses", sa.Column("slug", sa.String(length=120), nullable=True))

    business_table = sa.table(
        "businesses",
        sa.column("id", sa.Integer()),
        sa.column("name", sa.String()),
        sa.column("slug", sa.String()),
    )
    rows = bind.execute(
        sa.select(business_table.c.id, business_table.c.name, business_table.c.slug)
    ).mappings()
    occupied = {row["slug"] for row in rows if row["slug"]}

    # Stable ID suffixes make existing slugs collision-free without changing
    # any existing business ID or customer data.
    for row in bind.execute(
        sa.select(business_table.c.id, business_table.c.name, business_table.c.slug)
    ).mappings():
        if row["slug"]:
            continue
        suffix = f"-{row['id']}"
        base = _slug_base(row["name"])
        candidate = f"{base[:120 - len(suffix)].rstrip('-')}{suffix}"
        collision = 2
        while candidate in occupied:
            collision_suffix = f"-{row['id']}-{collision}"
            candidate = f"{base[:120 - len(collision_suffix)].rstrip('-')}{collision_suffix}"
            collision += 1
        bind.execute(
            business_table.update()
            .where(business_table.c.id == row["id"])
            .values(slug=candidate)
        )
        occupied.add(candidate)

    # Re-inspect because MySQL requires the current type when altering nullability.
    column = next(c for c in sa.inspect(bind).get_columns("businesses") if c["name"] == "slug")
    if column.get("nullable", True):
        if bind.dialect.name == "sqlite":
            with op.batch_alter_table("businesses") as batch_op:
                batch_op.alter_column(
                    "slug",
                    existing_type=sa.String(length=120),
                    nullable=False,
                )
        else:
            op.alter_column(
                "businesses",
                "slug",
                existing_type=sa.String(length=120),
                nullable=False,
            )

    if not any(
        index.get("name") == "uq_businesses_slug"
        for index in sa.inspect(bind).get_indexes("businesses")
    ):
        op.create_index("uq_businesses_slug", "businesses", ["slug"], unique=True)


def upgrade() -> None:
    bind = op.get_bind()
    _add_and_backfill_slugs(bind)
    _create_auth_tables_if_missing(bind)


def downgrade() -> None:
    bind = op.get_bind()
    tables = _table_names(bind)
    if "business_memberships" in tables:
        op.drop_table("business_memberships")
    if "users" in tables:
        op.drop_index("uq_users_email", table_name="users")
        op.drop_table("users")

    if "businesses" in tables:
        indexes = {index.get("name") for index in sa.inspect(bind).get_indexes("businesses")}
        if "uq_businesses_slug" in indexes:
            op.drop_index("uq_businesses_slug", table_name="businesses")
        columns = {column["name"] for column in sa.inspect(bind).get_columns("businesses")}
        if "slug" in columns:
            op.drop_column("businesses", "slug")
