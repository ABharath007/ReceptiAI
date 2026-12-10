"""Add session-bound MSG91 Widget verification transactions.

Revision ID: 20261209_05
Revises: 20261208_04
"""

import re

from alembic import op
import sqlalchemy as sa


revision = "20261209_05"
down_revision = "20261208_04"
branch_labels = None
depends_on = None

SESSION_UNIQUE_CONSTRAINT = "uq_conversation_sessions_business_id_id_20261209_05"
EXPECTED_TRANSACTION_STATUSES = {
    "pending",
    "verifying",
    "consumed",
    "failed",
    "expired",
    "superseded",
}


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "customer_verification_transactions" in inspector.get_table_names():
        missing_indexes = _validate_existing_widget_table(inspector)
        for name, columns, unique, predicate in missing_indexes:
            options = {}
            if predicate:
                options = {
                    "postgresql_where": sa.text(predicate),
                    "sqlite_where": sa.text(predicate),
                }
            op.create_index(name, "customer_verification_transactions", columns, unique=unique, **options)
        return

    if not _has_session_unique(inspector):
        if bind.dialect.name == "sqlite":
            with op.batch_alter_table("conversation_sessions") as batch_op:
                batch_op.create_unique_constraint(
                    SESSION_UNIQUE_CONSTRAINT, ["business_id", "id"]
                )
        else:
            op.create_unique_constraint(
                SESSION_UNIQUE_CONSTRAINT,
                "conversation_sessions",
                ["business_id", "id"],
            )

    op.create_table(
        "customer_verification_transactions",
        sa.Column("transaction_id_hash", sa.String(length=64), primary_key=True),
        sa.Column(
            "session_id",
            sa.Integer(),
            nullable=False,
        ),
        sa.Column(
            "business_id",
            sa.Integer(),
            sa.ForeignKey("businesses.id"),
            nullable=False,
        ),
        sa.Column("channel", sa.String(length=24), nullable=False),
        sa.Column("phone_hash", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('pending', 'verifying', 'consumed', 'failed', 'expired', 'superseded')",
            name="ck_customer_verification_transactions_status",
        ),
        sa.ForeignKeyConstraint(
            ["business_id", "session_id"],
            ["conversation_sessions.business_id", "conversation_sessions.id"],
            name="fk_customer_verification_transactions_business_session",
        ),
    )
    op.create_index(
        "ix_customer_verification_transactions_session_created",
        "customer_verification_transactions",
        ["session_id", "created_at"],
    )
    op.create_index(
        "ix_customer_verification_transactions_expiry",
        "customer_verification_transactions",
        ["status", "expires_at"],
    )
    op.create_index(
        "ix_customer_verification_transactions_phone_created",
        "customer_verification_transactions",
        ["business_id", "channel", "phone_hash", "created_at"],
    )
    op.create_index(
        "uq_customer_verification_transactions_pending_session",
        "customer_verification_transactions",
        ["session_id"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
        sqlite_where=sa.text("status = 'pending'"),
    )


def _validate_existing_widget_table(
    inspector,
) -> list[tuple[str, list[str], bool, str | None]]:
    """Accept create_all bootstrap only when it produced the expected schema."""
    table = "customer_verification_transactions"
    expected_columns = {
        "transaction_id_hash", "session_id", "business_id", "channel", "phone_hash",
        "status", "created_at", "expires_at", "claimed_at", "consumed_at",
    }
    actual_columns = {column["name"] for column in inspector.get_columns(table)}
    if actual_columns != expected_columns:
        raise RuntimeError(
            "Existing customer_verification_transactions table is incompatible with revision 20261209_05."
        )
    columns_by_name = {column["name"]: column for column in inspector.get_columns(table)}
    expected_types = {
        "transaction_id_hash": (sa.String, 64, None),
        "session_id": (sa.Integer, None, None),
        "business_id": (sa.Integer, None, None),
        "channel": (sa.String, 24, None),
        "phone_hash": (sa.String, 64, None),
        "status": (sa.String, 16, None),
        "created_at": (sa.DateTime, None, True),
        "expires_at": (sa.DateTime, None, True),
        "claimed_at": (sa.DateTime, None, True),
        "consumed_at": (sa.DateTime, None, True),
    }
    nullable_columns = {"claimed_at", "consumed_at"}
    for name, (type_class, length, timezone) in expected_types.items():
        column = columns_by_name[name]
        if inspector.dialect.name == "sqlite" and type_class is sa.DateTime:
            timezone = None
        if not _column_type_matches(
            column["type"], type_class, length=length, timezone=timezone
        ):
            raise RuntimeError(
                f"Existing Widget transaction column {name} has an incompatible type."
            )
        if column["nullable"] != (name in nullable_columns):
            raise RuntimeError(f"Existing Widget transaction column {name} has incompatible nullability.")
    if inspector.get_pk_constraint(table).get("constrained_columns") != ["transaction_id_hash"]:
        raise RuntimeError("Existing Widget transaction primary key is missing or incompatible.")

    checks = {item.get("name"): item.get("sqltext", "") for item in inspector.get_check_constraints(table)}
    if not _status_check_matches(
        checks.get("ck_customer_verification_transactions_status", "")
    ):
        raise RuntimeError("Existing Widget transaction status constraint is missing or incompatible.")

    indexes = {item["name"]: item for item in inspector.get_indexes(table)}
    required_indexes = {
        "ix_customer_verification_transactions_session_created": (False, ["session_id", "created_at"]),
        "ix_customer_verification_transactions_expiry": (False, ["status", "expires_at"]),
        "ix_customer_verification_transactions_phone_created": (False, ["business_id", "channel", "phone_hash", "created_at"]),
        "uq_customer_verification_transactions_pending_session": (True, ["session_id"]),
    }
    missing_indexes = []
    for name, (unique, columns) in required_indexes.items():
        actual = indexes.get(name)
        if actual is None:
            predicate = "status = 'pending'" if name == "uq_customer_verification_transactions_pending_session" else None
            missing_indexes.append((name, columns, unique, predicate))
            continue
        if actual.get("unique") != unique or actual.get("column_names") != columns:
            raise RuntimeError(f"Existing Widget transaction index {name} is missing or incompatible.")
        if name == "uq_customer_verification_transactions_pending_session":
            if not _pending_session_index_matches(actual, inspector.dialect.name):
                raise RuntimeError("Existing Widget pending-session index is not correctly filtered.")

    foreign_keys = inspector.get_foreign_keys(table)
    composite = any(
        fk.get("name") == "fk_customer_verification_transactions_business_session"
        and fk.get("constrained_columns") == ["business_id", "session_id"]
        and fk.get("referred_table") == "conversation_sessions"
        and fk.get("referred_columns") == ["business_id", "id"]
        for fk in foreign_keys
    )
    business = any(
        fk.get("constrained_columns") == ["business_id"]
        and fk.get("referred_table") == "businesses"
        and fk.get("referred_columns") == ["id"]
        for fk in foreign_keys
    )
    if not composite or not business:
        raise RuntimeError("Existing Widget transaction foreign keys are missing or incompatible.")

    if not _has_session_unique(inspector):
        raise RuntimeError("Conversation sessions lack the required business/session unique key.")
    return missing_indexes


def _has_session_unique(inspector) -> bool:
    if any(
        item.get("column_names") == ["business_id", "id"]
        for item in inspector.get_unique_constraints("conversation_sessions")
    ):
        return True
    return any(
        item.get("unique")
        and item.get("column_names") == ["business_id", "id"]
        and not item.get("dialect_options", {}).get("postgresql_where")
        and not item.get("dialect_options", {}).get("sqlite_where")
        for item in inspector.get_indexes("conversation_sessions")
    )


def _pending_session_index_matches(index, dialect_name: str) -> bool:
    if index.get("unique") not in (True, 1) or index.get("column_names") != ["session_id"]:
        return False

    dialect_options = index.get("dialect_options", {})
    predicate_key = {
        "postgresql": "postgresql_where",
        "sqlite": "sqlite_where",
    }.get(dialect_name)
    if predicate_key is None:
        return False
    predicate = dialect_options.get(predicate_key)
    if predicate is None:
        return False

    expression = str(predicate)
    literals = re.findall(r"'((?:''|[^'])*)'", expression)
    if literals != ["pending"]:
        return False

    normalized = re.sub(r"'(?:''|[^'])*'", "?", expression).lower()
    normalized = normalized.replace('"status"', "status")
    normalized = re.sub(
        r"::\s*(?:(?:pg_catalog)\.)?"
        r"(?:character varying|varchar|text)"
        r"(?:\s*\(\s*\d+\s*\))?",
        "",
        normalized,
    )
    normalized = re.sub(r"\s+", " ", normalized).strip()
    normalized = _strip_redundant_outer_parentheses(normalized)
    while True:
        unwrapped = re.sub(
            r"\(\s*(status|\?)\s*\)",
            r"\1",
            normalized,
        )
        if unwrapped == normalized:
            break
        normalized = unwrapped
    normalized = re.sub(r"\s+", " ", normalized).strip()
    normalized = _strip_redundant_outer_parentheses(normalized)
    return bool(re.fullmatch(r"status\s*=\s*\?", normalized))


def _column_type_matches(actual_type, expected_class, *, length=None, timezone=None) -> bool:
    if not isinstance(actual_type, expected_class):
        return False
    if length is not None and getattr(actual_type, "length", None) != length:
        return False
    if timezone is not None and getattr(actual_type, "timezone", None) != timezone:
        return False
    return True


def _status_check_matches(expression: str) -> bool:
    """Match SQLite and PostgreSQL renderings of the expected status check."""
    if not expression:
        return False

    normalized = expression.lower().replace('"status"', "status")
    normalized = re.sub(
        r"::\s*(?:character varying|varchar|text)"
        r"(?:\s*\(\s*\d+\s*\))?(?:\s*\[\s*\])?",
        "",
        normalized,
    )
    normalized = re.sub(r"\(\s*status\s*\)", "status", normalized)
    values = re.findall(r"'((?:''|[^'])*)'", normalized)
    if len(values) != len(EXPECTED_TRANSACTION_STATUSES):
        return False
    if set(values) != EXPECTED_TRANSACTION_STATUSES:
        return False

    expression_without_values = re.sub(
        r"'(?:''|[^'])*'", "?", normalized
    )
    expression_without_values = re.sub(
        r"\(\s*\?\s*\)", "?", expression_without_values
    )
    expression_without_values = re.sub(r"\s+", " ", expression_without_values).strip()
    expression_without_values = _strip_redundant_outer_parentheses(
        expression_without_values
    )
    placeholders = r"\?\s*(?:,\s*\?\s*){5}"
    if re.fullmatch(
        rf"status\s+in\s*\(\s*{placeholders}\s*\)",
        expression_without_values,
    ):
        return True

    any_match = re.fullmatch(
        r"status\s*=\s*any\s*\((.*)\)",
        expression_without_values,
    )
    if any_match is None:
        return False
    array_expression = _strip_redundant_outer_parentheses(
        any_match.group(1).strip()
    )
    return bool(
        re.fullmatch(
            rf"array\s*\[\s*{placeholders}\s*\]",
            array_expression,
        )
    )


def _strip_redundant_outer_parentheses(expression: str) -> str:
    while expression.startswith("(") and expression.endswith(")"):
        depth = 0
        wraps_entire_expression = True
        for index, character in enumerate(expression):
            if character == "(":
                depth += 1
            elif character == ")":
                depth -= 1
                if depth == 0 and index != len(expression) - 1:
                    wraps_entire_expression = False
                    break
        if not wraps_entire_expression:
            break
        expression = expression[1:-1].strip()
    return expression


def downgrade() -> None:
    op.drop_table("customer_verification_transactions")
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if any(
        item.get("name") == SESSION_UNIQUE_CONSTRAINT
        for item in inspector.get_unique_constraints("conversation_sessions")
    ):
        if bind.dialect.name == "sqlite":
            with op.batch_alter_table("conversation_sessions") as batch_op:
                batch_op.drop_constraint(SESSION_UNIQUE_CONSTRAINT, type_="unique")
        else:
            op.drop_constraint(
                SESSION_UNIQUE_CONSTRAINT,
                "conversation_sessions",
                type_="unique",
            )
