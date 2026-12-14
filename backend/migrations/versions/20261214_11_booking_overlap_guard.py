"""Prevent overlapping BOOKED appointments per resource.

Adds a PostgreSQL partial exclusion constraint over half-open
``[appointment_date + start_time, appointment_date + end_time)`` intervals
for ``status = 'BOOKED'`` rows, backed by ``btree_gist``. A preflight scan
fails the migration with a diagnostic if existing BOOKED data already
overlaps or contains invalid intervals; no data is modified.

On SQLite the exclusion constraint is a no-op (documented limitation);
concurrency protection there relies on service-layer row locking.

Also adds a uniqueness guard on ``appointment_services`` links.

Revision ID: 20261214_11
Revises: 20261214_10
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy import text


revision = "20261214_11"
down_revision = "20261214_10"
branch_labels = None
depends_on = None


_OVERLAP_CONSTRAINT = "excl_appointments_booked_no_overlap"
_LINK_UNIQUE_CONSTRAINT = "uq_appointment_services_appointment_service"


def _run_preflight(bind) -> None:
    overlaps = bind.execute(
        text(
            """
            SELECT a.id AS first_appointment_id,
                   b.id AS second_appointment_id,
                   a.business_id,
                   a.resource_id,
                   a.appointment_date
            FROM appointments a
            JOIN appointments b
              ON a.business_id = b.business_id
             AND a.resource_id = b.resource_id
             AND a.appointment_date = b.appointment_date
             AND a.id < b.id
            WHERE a.status = 'BOOKED'
              AND b.status = 'BOOKED'
              AND a.start_time < b.end_time
              AND b.start_time < a.end_time
            ORDER BY a.id, b.id
            """
        )
    ).fetchall()

    invalid_intervals = bind.execute(
        text(
            """
            SELECT id, business_id, resource_id, appointment_date,
                   start_time, end_time
            FROM appointments
            WHERE status = 'BOOKED'
              AND end_time <= start_time
            ORDER BY id
            """
        )
    ).fetchall()

    problems = []
    if overlaps:
        detail = ", ".join(
            f"appointments {row.first_appointment_id} and "
            f"{row.second_appointment_id} (business_id={row.business_id}, "
            f"resource_id={row.resource_id}, "
            f"date={row.appointment_date})"
            for row in overlaps[:20]
        )
        suffix = (
            f" ... and {len(overlaps) - 20} more"
            if len(overlaps) > 20
            else ""
        )
        problems.append(
            f"{len(overlaps)} overlapping BOOKED appointment pair(s): "
            f"{detail}{suffix}"
        )
    if invalid_intervals:
        detail = ", ".join(
            f"appointment {row.id} (business_id={row.business_id}, "
            f"resource_id={row.resource_id}, date={row.appointment_date}, "
            f"{row.start_time}-{row.end_time})"
            for row in invalid_intervals[:20]
        )
        suffix = (
            f" ... and {len(invalid_intervals) - 20} more"
            if len(invalid_intervals) > 20
            else ""
        )
        problems.append(
            f"{len(invalid_intervals)} BOOKED appointment(s) with "
            f"end_time <= start_time: {detail}{suffix}"
        )

    if problems:
        raise RuntimeError(
            "Cannot add booking overlap constraint; resolve the following "
            "existing data first (no rows were modified): "
            + "; ".join(problems)
        )


def upgrade() -> None:
    bind = op.get_bind()
    # The appointment tables predate the Alembic chain and are created via
    # ``Base.metadata.create_all``; minimal/legacy schemas may not have them.
    # Apply each change only where its target table actually exists.
    existing_tables = set(sa.inspect(bind).get_table_names())

    if "appointment_services" in existing_tables:
        with op.batch_alter_table("appointment_services") as batch_op:
            batch_op.create_unique_constraint(
                _LINK_UNIQUE_CONSTRAINT,
                ["appointment_id", "service_id"],
            )

    if bind.dialect.name != "postgresql" or "appointments" not in existing_tables:
        return

    _run_preflight(bind)

    op.execute("CREATE EXTENSION IF NOT EXISTS btree_gist")
    op.execute(
        f"""
        ALTER TABLE appointments
        ADD CONSTRAINT {_OVERLAP_CONSTRAINT}
        EXCLUDE USING gist (
            business_id WITH =,
            resource_id WITH =,
            tsrange(
                appointment_date + start_time,
                appointment_date + end_time
            ) WITH &&
        ) WHERE (status = 'BOOKED')
        """
    )


def downgrade() -> None:
    bind = op.get_bind()
    existing_tables = set(sa.inspect(bind).get_table_names())

    if (
        bind.dialect.name == "postgresql"
        and "appointments" in existing_tables
    ):
        op.execute(
            f"ALTER TABLE appointments "
            f"DROP CONSTRAINT IF EXISTS {_OVERLAP_CONSTRAINT}"
        )

    if "appointment_services" in existing_tables:
        with op.batch_alter_table("appointment_services") as batch_op:
            batch_op.drop_constraint(
                _LINK_UNIQUE_CONSTRAINT,
                type_="unique",
            )
