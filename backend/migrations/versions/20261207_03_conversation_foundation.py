"""Add anonymous sessions and structured conversation events.

Revision ID: 20261207_03
Revises: 20261207_02
Create Date: 2026-12-07
"""

from datetime import datetime, timezone
import hashlib

from alembic import op
import sqlalchemy as sa
from sqlalchemy import text


revision = "20261207_03"
down_revision = "20261207_02"
branch_labels = None
depends_on = None


SESSION_UNIQUES = {
    "uq_conversation_sessions_access_token": [
        "business_id",
        "channel",
        "access_token_hash",
    ],
    "uq_conversation_sessions_active_identity": [
        "business_id",
        "channel",
        "active_identity_hash",
    ],
}
MESSAGE_UNIQUES = {
    "uq_conversation_messages_session_sequence": ["session_id", "sequence_no"],
    "uq_conversation_messages_session_idempotency": [
        "session_id",
        "idempotency_key",
    ],
    "uq_conversation_messages_session_provider_id": [
        "session_id",
        "provider_message_id",
    ],
}


def _table_names(bind) -> set[str]:
    return set(sa.inspect(bind).get_table_names())


def _require_conversation_tables(bind) -> None:
    required = {
        "customers",
        "conversation_sessions",
        "conversation_messages",
        "conversation_summaries",
    }
    missing = sorted(required - _table_names(bind))
    if missing:
        raise RuntimeError(
            "Conversation migration requires the existing conversation schema; "
            f"missing tables: {', '.join(missing)}. Initialize the application "
            "schema before upgrading a fresh database."
        )


def _check_customer_business_consistency(bind) -> None:
    mismatches = bind.execute(
        text(
            "SELECT s.id, s.business_id, s.customer_id "
            "FROM conversation_sessions AS s "
            "LEFT JOIN customers AS c ON c.id = s.customer_id "
            "WHERE s.customer_id IS NOT NULL "
            "AND (c.id IS NULL OR c.business_id <> s.business_id) "
            "ORDER BY s.id"
        )
    ).all()
    if mismatches:
        examples = "; ".join(
            f"session_id={row.id}, business_id={row.business_id}, "
            f"customer_id={row.customer_id}"
            for row in mismatches[:10]
        )
        extra = "" if len(mismatches) <= 10 else f"; and {len(mismatches) - 10} more"
        raise RuntimeError(
            "Cannot add the conversation customer/business constraint: found "
            f"{len(mismatches)} mismatched legacy session(s). Review and repair "
            f"these records explicitly before retrying: {examples}{extra}."
        )


def _has_unique(bind, table_name: str, name: str, columns: list[str]) -> bool:
    inspector = sa.inspect(bind)
    if any(
        item.get("name") == name
        and item.get("column_names") == columns
        for item in inspector.get_unique_constraints(table_name)
    ):
        return True
    return any(
        item.get("name") == name
        and item.get("unique")
        and item.get("column_names") == columns
        for item in inspector.get_indexes(table_name)
    )


def _has_composite_customer_fk(bind) -> bool:
    return any(
        foreign_key.get("name") == "fk_conversation_sessions_business_customer"
        and foreign_key.get("constrained_columns") == ["business_id", "customer_id"]
        and foreign_key.get("referred_table") == "customers"
        and foreign_key.get("referred_columns") == ["business_id", "id"]
        for foreign_key in sa.inspect(bind).get_foreign_keys("conversation_sessions")
    )


def _has_check(bind, table_name: str, name: str) -> bool:
    return any(
        check.get("name") == name
        for check in sa.inspect(bind).get_check_constraints(table_name)
    )


def _add_column_if_missing(bind, table_name: str, column: sa.Column) -> None:
    existing = {
        item["name"] for item in sa.inspect(bind).get_columns(table_name)
    }
    if column.name not in existing:
        op.add_column(table_name, column)


def _coerce_legacy_datetime(value, *, field_name: str) -> datetime | None:
    """Convert SQLite's textual DATETIME result without assigning a timezone.

    SQLAlchemy's SQLite DateTime storage uses ISO-style SQL timestamp text. Raw
    SQL aggregates bypass the DateTime result processor, so MAX(created_at) may
    arrive as a string even though the corresponding model column is DateTime.
    ``fromisoformat`` preserves naive values as naive and preserves any explicit
    offset that was actually stored.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        raise TypeError(
            f"Unsupported legacy timestamp type for {field_name}: "
            f"{type(value).__name__}."
        )

    timestamp = value.strip()
    if not timestamp:
        raise ValueError(f"Empty legacy timestamp for {field_name}.")
    if timestamp.endswith(("Z", "z")):
        timestamp = timestamp[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(timestamp)
    except ValueError as exc:
        raise ValueError(
            f"Invalid legacy timestamp for {field_name}: {value!r}. "
            "Expected an ISO/SQL datetime value."
        ) from exc


def _backfill_session_columns(bind) -> None:
    sessions = sa.table(
        "conversation_sessions",
        sa.column("id", sa.Integer()),
        sa.column("business_id", sa.Integer()),
        sa.column("started_at", sa.DateTime(timezone=True)),
        sa.column("ended_at", sa.DateTime(timezone=True)),
        sa.column("channel", sa.String(length=24)),
        sa.column("status", sa.String(length=24)),
        sa.column("access_token_hash", sa.String(length=64)),
        sa.column("channel_identity_hash", sa.String(length=64)),
        sa.column("active_identity_hash", sa.String(length=64)),
        sa.column("last_activity_at", sa.DateTime(timezone=True)),
    )
    latest_messages = dict(
        bind.execute(
            text(
                "SELECT session_id, MAX(created_at) AS latest_message_at "
                "FROM conversation_messages GROUP BY session_id"
            )
        ).all()
    )
    now = datetime.now(timezone.utc)
    for row in bind.execute(sa.select(sessions)).mappings():
        values = {}
        latest_message_at = _coerce_legacy_datetime(
            latest_messages.get(row["id"]),
            field_name=f"conversation_sessions.id={row['id']} latest message",
        )
        started_at = _coerce_legacy_datetime(
            row["started_at"],
            field_name=f"conversation_sessions.id={row['id']} started_at",
        )
        if row["channel"] is None:
            values["channel"] = "web"
        if row["status"] is None:
            values["status"] = "closed" if row["ended_at"] is not None else "active"
        if row["channel_identity_hash"] is None:
            # This is an internal migration identity, never a bearer credential.
            identity = f"legacy-web-session:{row['business_id']}:{row['id']}"
            values["channel_identity_hash"] = hashlib.sha256(
                identity.encode("utf-8")
            ).hexdigest()
        if row["last_activity_at"] is None:
            values["last_activity_at"] = latest_message_at or started_at or now
        if row["status"] in {"closed", "expired"}:
            if row["access_token_hash"] is not None:
                values["access_token_hash"] = None
            if row["active_identity_hash"] is not None:
                values["active_identity_hash"] = None
        if values:
            bind.execute(
                sessions.update().where(sessions.c.id == row["id"]).values(**values)
            )


def _backfill_message_columns(bind) -> None:
    messages = sa.table(
        "conversation_messages",
        sa.column("id", sa.Integer()),
        sa.column("session_id", sa.Integer()),
        sa.column("sender", sa.String(length=50)),
        sa.column("sequence_no", sa.Integer()),
        sa.column("event_type", sa.String(length=32)),
    )
    sequence_by_session: dict[int, int] = {}
    last_id = 0
    while True:
        # Keyset pagination avoids updating through an open streaming cursor,
        # which is not consistently supported by MySQL drivers.
        rows = bind.execute(
            sa.select(messages)
            .where(messages.c.id > last_id)
            .order_by(messages.c.id)
            .limit(500)
        ).mappings().all()
        if not rows:
            break

        for row in rows:
            session_id = row["session_id"]
            sequence_no = sequence_by_session.get(session_id, 0) + 1
            sequence_by_session[session_id] = sequence_no
            sender = (row["sender"] or "").casefold()
            event_type = {
                "user": "user_message",
                "assistant": "assistant_message",
            }.get(sender, "legacy_message")
            bind.execute(
                messages.update()
                .where(messages.c.id == row["id"])
                .values(sequence_no=sequence_no, event_type=event_type)
            )
            last_id = row["id"]


def _ensure_customer_composite_unique(bind) -> None:
    if _has_unique(
        bind,
        "customers",
        "uq_customers_business_id_id",
        ["business_id", "id"],
    ):
        return
    if bind.dialect.name == "sqlite":
        with op.batch_alter_table("customers", recreate="always") as batch_op:
            batch_op.create_unique_constraint(
                "uq_customers_business_id_id",
                ["business_id", "id"],
            )
    else:
        op.create_unique_constraint(
            "uq_customers_business_id_id",
            "customers",
            ["business_id", "id"],
        )


def _ensure_session_constraints(bind) -> None:
    inspector = sa.inspect(bind)
    session_columns = {
        item["name"]: item
        for item in inspector.get_columns("conversation_sessions")
    }
    need_nullable_customer = not session_columns["customer_id"].get("nullable", True)
    need_composite_fk = not _has_composite_customer_fk(bind)
    session_uniques = {
        name: not _has_unique(
            bind,
            "conversation_sessions",
            name,
            columns,
        )
        for name, columns in SESSION_UNIQUES.items()
    }
    need_status_check = not _has_check(
        bind,
        "conversation_sessions",
        "ck_conversation_sessions_status",
    )
    need_credential_check = not _has_check(
        bind,
        "conversation_sessions",
        "ck_conversation_sessions_closed_credentials_cleared",
    )

    if bind.dialect.name == "sqlite":
        if any(
            [
                need_nullable_customer,
                need_composite_fk,
                any(session_uniques.values()),
                need_status_check,
                need_credential_check,
            ]
        ):
            with op.batch_alter_table(
                "conversation_sessions",
                recreate="always",
            ) as batch_op:
                if need_nullable_customer:
                    batch_op.alter_column(
                        "customer_id",
                        existing_type=sa.Integer(),
                        existing_nullable=False,
                        nullable=True,
                    )
                if need_composite_fk:
                    batch_op.create_foreign_key(
                        "fk_conversation_sessions_business_customer",
                        "customers",
                        ["business_id", "customer_id"],
                        ["business_id", "id"],
                    )
                for name, columns in SESSION_UNIQUES.items():
                    if session_uniques[name]:
                        batch_op.create_unique_constraint(name, columns)
                if need_status_check:
                    batch_op.create_check_constraint(
                        "ck_conversation_sessions_status",
                        "status IN ('active', 'closed', 'expired')",
                    )
                if need_credential_check:
                    batch_op.create_check_constraint(
                        "ck_conversation_sessions_closed_credentials_cleared",
                        "status = 'active' OR "
                        "(access_token_hash IS NULL AND active_identity_hash IS NULL)",
                    )
        return

    if need_nullable_customer:
        op.alter_column(
            "conversation_sessions",
            "customer_id",
            existing_type=sa.Integer(),
            existing_nullable=False,
            nullable=True,
        )
    if need_composite_fk:
        op.create_foreign_key(
            "fk_conversation_sessions_business_customer",
            "conversation_sessions",
            "customers",
            ["business_id", "customer_id"],
            ["business_id", "id"],
        )
    for name, columns in SESSION_UNIQUES.items():
        if session_uniques[name]:
            op.create_unique_constraint(
                name,
                "conversation_sessions",
                columns,
            )
    if need_status_check:
        op.create_check_constraint(
            "ck_conversation_sessions_status",
            "conversation_sessions",
            "status IN ('active', 'closed', 'expired')",
        )
    if need_credential_check:
        op.create_check_constraint(
            "ck_conversation_sessions_closed_credentials_cleared",
            "conversation_sessions",
            "status = 'active' OR "
            "(access_token_hash IS NULL AND active_identity_hash IS NULL)",
        )


def _ensure_message_constraints(bind) -> None:
    inspector = sa.inspect(bind)
    columns = {
        item["name"]: item
        for item in inspector.get_columns("conversation_messages")
    }
    need_event_not_null = columns["event_type"].get("nullable", True)
    message_uniques = {
        name: not _has_unique(
            bind,
            "conversation_messages",
            name,
            unique_columns,
        )
        for name, unique_columns in MESSAGE_UNIQUES.items()
    }
    need_event_check = not _has_check(
        bind,
        "conversation_messages",
        "ck_conversation_messages_event_type",
    )
    if bind.dialect.name == "sqlite":
        if any([need_event_not_null, any(message_uniques.values()), need_event_check]):
            with op.batch_alter_table(
                "conversation_messages",
                recreate="always",
            ) as batch_op:
                if need_event_not_null:
                    batch_op.alter_column(
                        "event_type",
                        existing_type=sa.String(length=32),
                        existing_nullable=True,
                        nullable=False,
                        server_default="legacy_message",
                    )
                for name, unique_columns in MESSAGE_UNIQUES.items():
                    if message_uniques[name]:
                        batch_op.create_unique_constraint(name, unique_columns)
                if need_event_check:
                    batch_op.create_check_constraint(
                        "ck_conversation_messages_event_type",
                        "event_type IN ('user_message', 'assistant_message', 'tool_call', "
                        "'tool_result', 'tool_error', 'legacy_message')",
                    )
        return

    if need_event_not_null:
        op.alter_column(
            "conversation_messages",
            "event_type",
            existing_type=sa.String(length=32),
            existing_nullable=True,
            nullable=False,
            server_default="legacy_message",
        )
    for name, unique_columns in MESSAGE_UNIQUES.items():
        if message_uniques[name]:
            op.create_unique_constraint(
                name,
                "conversation_messages",
                unique_columns,
            )
    if need_event_check:
        op.create_check_constraint(
            "ck_conversation_messages_event_type",
            "conversation_messages",
            "event_type IN ('user_message', 'assistant_message', 'tool_call', "
            "'tool_result', 'tool_error', 'legacy_message')",
        )


def _create_index_if_missing(
    bind,
    *,
    name: str,
    table_name: str,
    columns: list[str],
) -> None:
    if not any(
        index.get("name") == name
        for index in sa.inspect(bind).get_indexes(table_name)
    ):
        op.create_index(name, table_name, columns, unique=False)


def upgrade() -> None:
    bind = op.get_bind()
    _require_conversation_tables(bind)
    # This check occurs before any DDL or backfill so a bad legacy reference
    # fails without silently changing customer/session associations.
    _check_customer_business_consistency(bind)

    _add_column_if_missing(
        bind,
        "conversation_sessions",
        sa.Column("channel", sa.String(length=24), nullable=True),
    )
    _add_column_if_missing(
        bind,
        "conversation_sessions",
        sa.Column("status", sa.String(length=24), nullable=True),
    )
    _add_column_if_missing(
        bind,
        "conversation_sessions",
        sa.Column("access_token_hash", sa.String(length=64), nullable=True),
    )
    _add_column_if_missing(
        bind,
        "conversation_sessions",
        sa.Column("channel_identity_hash", sa.String(length=64), nullable=True),
    )
    _add_column_if_missing(
        bind,
        "conversation_sessions",
        sa.Column("active_identity_hash", sa.String(length=64), nullable=True),
    )
    _add_column_if_missing(
        bind,
        "conversation_sessions",
        sa.Column("last_activity_at", sa.DateTime(timezone=True), nullable=True),
    )
    _add_column_if_missing(
        bind,
        "conversation_sessions",
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
    )

    for column in (
        sa.Column("sequence_no", sa.Integer(), nullable=True),
        sa.Column("event_type", sa.String(length=32), nullable=True),
        sa.Column("tool_calls", sa.JSON(), nullable=True),
        sa.Column("event_data", sa.JSON(), nullable=True),
        sa.Column("tool_call_id", sa.String(length=255), nullable=True),
        sa.Column("tool_name", sa.String(length=255), nullable=True),
        sa.Column("turn_id", sa.String(length=36), nullable=True),
        sa.Column("idempotency_key", sa.String(length=255), nullable=True),
        sa.Column("provider_message_id", sa.String(length=255), nullable=True),
    ):
        _add_column_if_missing(bind, "conversation_messages", column)

    _add_column_if_missing(
        bind,
        "conversation_summaries",
        sa.Column("through_sequence_no", sa.Integer(), nullable=True),
    )

    _backfill_session_columns(bind)
    _backfill_message_columns(bind)
    _ensure_customer_composite_unique(bind)
    _ensure_session_constraints(bind)
    _ensure_message_constraints(bind)

    _create_index_if_missing(
        bind,
        name="ix_conversation_sessions_business_status",
        table_name="conversation_sessions",
        columns=["business_id", "status"],
    )
    _create_index_if_missing(
        bind,
        name="ix_conversation_sessions_channel_identity",
        table_name="conversation_sessions",
        columns=["business_id", "channel", "channel_identity_hash"],
    )
    _create_index_if_missing(
        bind,
        name="ix_conversation_messages_session_turn",
        table_name="conversation_messages",
        columns=["session_id", "turn_id"],
    )
    _create_index_if_missing(
        bind,
        name="ix_conversation_summaries_session_id",
        table_name="conversation_summaries",
        columns=["session_id"],
    )

    # Set server defaults and required nullability after the existing rows are
    # populated. The defaults keep legacy CRUD writes functional during the
    # separate conversation-service implementation.
    session_columns = {
        item["name"]: item
        for item in sa.inspect(bind).get_columns("conversation_sessions")
    }
    message_columns = {
        item["name"]: item
        for item in sa.inspect(bind).get_columns("conversation_messages")
    }
    if bind.dialect.name == "sqlite":
        with op.batch_alter_table(
            "conversation_sessions",
            recreate="always",
        ) as batch_op:
            if session_columns["channel"].get("nullable", True):
                batch_op.alter_column(
                    "channel",
                    existing_type=sa.String(length=24),
                    existing_nullable=True,
                    nullable=False,
                    server_default="web",
                )
            if session_columns["status"].get("nullable", True):
                batch_op.alter_column(
                    "status",
                    existing_type=sa.String(length=24),
                    existing_nullable=True,
                    nullable=False,
                    server_default="active",
                )
            if session_columns["last_activity_at"].get("nullable", True):
                batch_op.alter_column(
                    "last_activity_at",
                    existing_type=sa.DateTime(timezone=True),
                    existing_nullable=True,
                    nullable=False,
                    server_default=sa.func.now(),
                )
        with op.batch_alter_table(
            "conversation_messages",
            recreate="always",
        ) as batch_op:
            if message_columns["event_type"].get("nullable", True):
                batch_op.alter_column(
                    "event_type",
                    existing_type=sa.String(length=32),
                    existing_nullable=True,
                    nullable=False,
                    server_default="legacy_message",
                )
    else:
        for column_name, column_type, default in (
            ("channel", sa.String(length=24), "web"),
            ("status", sa.String(length=24), "active"),
        ):
            if session_columns[column_name].get("nullable", True):
                op.alter_column(
                    "conversation_sessions",
                    column_name,
                    existing_type=column_type,
                    existing_nullable=True,
                    nullable=False,
                    server_default=default,
                )
        if session_columns["last_activity_at"].get("nullable", True):
            op.alter_column(
                "conversation_sessions",
                "last_activity_at",
                existing_type=sa.DateTime(timezone=True),
                existing_nullable=True,
                nullable=False,
                server_default=sa.func.now(),
            )
        if message_columns["event_type"].get("nullable", True):
            op.alter_column(
                "conversation_messages",
                "event_type",
                existing_type=sa.String(length=32),
                existing_nullable=True,
                nullable=False,
                server_default="legacy_message",
            )


def downgrade() -> None:
    bind = op.get_bind()
    if not {"conversation_sessions", "conversation_messages", "customers"}.issubset(
        _table_names(bind)
    ):
        return

    anonymous_count = bind.execute(
        text(
            "SELECT COUNT(*) FROM conversation_sessions "
            "WHERE customer_id IS NULL"
        )
    ).scalar_one()
    if anonymous_count:
        raise RuntimeError(
            "Cannot downgrade the conversation foundation while anonymous "
            f"sessions exist ({anonymous_count} row(s)); the previous schema "
            "requires customer_id. Preserve or explicitly resolve these sessions "
            "before retrying."
        )

    if bind.dialect.name == "sqlite":
        with op.batch_alter_table(
            "conversation_messages",
            recreate="always",
        ) as batch_op:
            for name, columns in reversed(list(MESSAGE_UNIQUES.items())):
                if _has_unique(bind, "conversation_messages", name, columns):
                    batch_op.drop_constraint(name, type_="unique")
            if _has_check(
                bind,
                "conversation_messages",
                "ck_conversation_messages_event_type",
            ):
                batch_op.drop_constraint(
                    "ck_conversation_messages_event_type",
                    type_="check",
                )
            for column in (
                "provider_message_id",
                "idempotency_key",
                "turn_id",
                "tool_name",
                "tool_call_id",
                "event_data",
                "tool_calls",
                "event_type",
                "sequence_no",
            ):
                if column in {
                    item["name"]
                    for item in sa.inspect(bind).get_columns("conversation_messages")
                }:
                    batch_op.drop_column(column)
        with op.batch_alter_table("conversation_summaries", recreate="always") as batch_op:
            batch_op.drop_column("through_sequence_no")
        with op.batch_alter_table(
            "conversation_sessions",
            recreate="always",
        ) as batch_op:
            for name in (
                "ck_conversation_sessions_closed_credentials_cleared",
                "ck_conversation_sessions_status",
            ):
                if _has_check(bind, "conversation_sessions", name):
                    batch_op.drop_constraint(name, type_="check")
            for name, columns in reversed(list(SESSION_UNIQUES.items())):
                if _has_unique(bind, "conversation_sessions", name, columns):
                    batch_op.drop_constraint(name, type_="unique")
            if _has_composite_customer_fk(bind):
                batch_op.drop_constraint(
                    "fk_conversation_sessions_business_customer",
                    type_="foreignkey",
                )
            if not {
                item["name"] for item in sa.inspect(bind).get_indexes("conversation_sessions")
            }.isdisjoint(
                {
                    "ix_conversation_sessions_business_status",
                    "ix_conversation_sessions_channel_identity",
                }
            ):
                for name in (
                    "ix_conversation_sessions_business_status",
                    "ix_conversation_sessions_channel_identity",
                ):
                    if name in {
                        item["name"]
                        for item in sa.inspect(bind).get_indexes("conversation_sessions")
                    }:
                        batch_op.drop_index(name)
            batch_op.alter_column(
                "customer_id",
                existing_type=sa.Integer(),
                existing_nullable=True,
                nullable=False,
            )
            for column in (
                "expires_at",
                "last_activity_at",
                "active_identity_hash",
                "channel_identity_hash",
                "access_token_hash",
                "status",
                "channel",
            ):
                batch_op.drop_column(column)
        with op.batch_alter_table("customers", recreate="always") as batch_op:
            if _has_unique(
                bind,
                "customers",
                "uq_customers_business_id_id",
                ["business_id", "id"],
            ):
                batch_op.drop_constraint(
                    "uq_customers_business_id_id",
                    type_="unique",
                )
    else:
        for table_name, index_name in (
            ("conversation_sessions", "ix_conversation_sessions_business_status"),
            ("conversation_sessions", "ix_conversation_sessions_channel_identity"),
            ("conversation_messages", "ix_conversation_messages_session_turn"),
            ("conversation_summaries", "ix_conversation_summaries_session_id"),
        ):
            if any(
                index.get("name") == index_name
                for index in sa.inspect(bind).get_indexes(table_name)
            ):
                op.drop_index(index_name, table_name=table_name)
        for name, columns in reversed(list(MESSAGE_UNIQUES.items())):
            if _has_unique(bind, "conversation_messages", name, columns):
                op.drop_constraint(name, "conversation_messages", type_="unique")
        if _has_check(
            bind,
            "conversation_messages",
            "ck_conversation_messages_event_type",
        ):
            op.drop_constraint(
                "ck_conversation_messages_event_type",
                "conversation_messages",
                type_="check",
            )
        for column in (
            "provider_message_id",
            "idempotency_key",
            "turn_id",
            "tool_name",
            "tool_call_id",
            "event_data",
            "tool_calls",
            "event_type",
            "sequence_no",
        ):
            op.drop_column("conversation_messages", column)
        op.drop_column("conversation_summaries", "through_sequence_no")
        for name, columns in reversed(list(SESSION_UNIQUES.items())):
            if _has_unique(bind, "conversation_sessions", name, columns):
                op.drop_constraint(name, "conversation_sessions", type_="unique")
        for name in (
            "ck_conversation_sessions_closed_credentials_cleared",
            "ck_conversation_sessions_status",
        ):
            if _has_check(bind, "conversation_sessions", name):
                op.drop_constraint(name, "conversation_sessions", type_="check")
        if _has_composite_customer_fk(bind):
            op.drop_constraint(
                "fk_conversation_sessions_business_customer",
                "conversation_sessions",
                type_="foreignkey",
            )
        op.alter_column(
            "conversation_sessions",
            "customer_id",
            existing_type=sa.Integer(),
            existing_nullable=True,
            nullable=False,
        )
        for column in (
            "expires_at",
            "last_activity_at",
            "active_identity_hash",
            "channel_identity_hash",
            "access_token_hash",
            "status",
            "channel",
        ):
            op.drop_column("conversation_sessions", column)
        if _has_unique(
            bind,
            "customers",
            "uq_customers_business_id_id",
            ["business_id", "id"],
        ):
            op.drop_constraint(
                "uq_customers_business_id_id",
                "customers",
                type_="unique",
            )
