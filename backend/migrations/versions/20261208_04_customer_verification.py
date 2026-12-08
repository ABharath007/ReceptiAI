"""Add session-bound OTP challenges and verified customer identity.

Revision ID: 20261208_04
Revises: 20261207_03
"""

from alembic import op
import sqlalchemy as sa


revision = "20261208_04"
down_revision = "20261207_03"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    duplicate = bind.execute(sa.text(
        "SELECT business_id, phone, COUNT(*) AS n FROM customers "
        "GROUP BY business_id, phone HAVING COUNT(*) > 1 LIMIT 1"
    )).first()
    if duplicate:
        customer_ids = bind.execute(
            sa.text(
                "SELECT id FROM customers "
                "WHERE business_id = :business_id AND phone = :phone "
                "ORDER BY id"
            ),
            {"business_id": duplicate.business_id, "phone": duplicate.phone},
        ).scalars().all()
        raise RuntimeError(
            "Cannot enforce customer phone uniqueness: duplicate business/phone "
            "identity exists for "
            f"business_id={duplicate.business_id}, phone={duplicate.phone!r}, "
            f"customer_ids={customer_ids}. Resolve "
            "duplicates explicitly before retrying; no customer will be merged."
        )

    existing = {column["name"] for column in sa.inspect(bind).get_columns("conversation_sessions")}
    if "customer_verified_at" not in existing:
        op.add_column("conversation_sessions", sa.Column("customer_verified_at", sa.DateTime(timezone=True), nullable=True))
    if "verified_phone_hash" not in existing:
        op.add_column("conversation_sessions", sa.Column("verified_phone_hash", sa.String(64), nullable=True))

    if not any(index.get("name") == "uq_customers_business_phone" for index in sa.inspect(bind).get_indexes("customers")):
        op.create_index("uq_customers_business_phone", "customers", ["business_id", "phone"], unique=True)

    if "customer_verification_challenges" not in sa.inspect(bind).get_table_names():
        op.create_table(
            "customer_verification_challenges",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("session_id", sa.Integer(), sa.ForeignKey("conversation_sessions.id"), nullable=False),
            sa.Column("business_id", sa.Integer(), sa.ForeignKey("businesses.id"), nullable=False),
            sa.Column("channel", sa.String(24), nullable=False),
            sa.Column("phone_hash", sa.String(64), nullable=False),
            sa.Column("otp_hash", sa.String(64), nullable=False),
            sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("locked_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_customer_verification_session_created", "customer_verification_challenges", ["session_id", "created_at"])
        op.create_index("ix_customer_verification_phone_created", "customer_verification_challenges", ["business_id", "channel", "phone_hash", "created_at"])

    if "customer_verification_rate_limits" not in sa.inspect(bind).get_table_names():
        op.create_table(
            "customer_verification_rate_limits",
            sa.Column("business_id", sa.Integer(), sa.ForeignKey("businesses.id"), primary_key=True),
            sa.Column("channel", sa.String(24), primary_key=True),
            sa.Column("phone_hash", sa.String(64), primary_key=True),
            sa.Column("window_started_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("send_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("last_sent_at", sa.DateTime(timezone=True), nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    if "customer_verification_challenges" in sa.inspect(bind).get_table_names():
        op.drop_table("customer_verification_challenges")
    if "customer_verification_rate_limits" in sa.inspect(bind).get_table_names():
        op.drop_table("customer_verification_rate_limits")
    if any(index.get("name") == "uq_customers_business_phone" for index in sa.inspect(bind).get_indexes("customers")):
        op.drop_index("uq_customers_business_phone", table_name="customers")
    columns = {column["name"] for column in sa.inspect(bind).get_columns("conversation_sessions")}
    if "verified_phone_hash" in columns:
        op.drop_column("conversation_sessions", "verified_phone_hash")
    if "customer_verified_at" in columns:
        op.drop_column("conversation_sessions", "customer_verified_at")
