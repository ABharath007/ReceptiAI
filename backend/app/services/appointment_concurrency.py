from datetime import datetime

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.appointment import Appointment
from app.models.resource import Resource


def lock_resource_for_update(
    db: Session,
    *,
    resource_id: int,
    business_id: int | None = None,
) -> Resource:
    """Row-lock a resource so schedule mutations on it serialize.

    The lock is held until the owning transaction commits or rolls back.
    When ``business_id`` is supplied the resource must belong to that
    tenant, which doubles as the existence/authorization check.
    """
    query = db.query(Resource).filter(Resource.id == resource_id)
    if business_id is not None:
        query = query.filter(Resource.business_id == business_id)
    resource = query.with_for_update().first()
    if resource is None:
        raise HTTPException(status_code=404, detail="Resource not found")
    return resource


def lock_resources_for_update(
    db: Session,
    resource_ids,
) -> list[Resource]:
    """Lock multiple resources in ascending id order to avoid deadlocks."""
    locked = []
    for resource_id in sorted(set(resource_ids)):
        locked.append(lock_resource_for_update(db, resource_id=resource_id))
    return locked


def validate_appointment_window(
    db: Session,
    *,
    business_id: int,
    resource_id: int,
    appointment_date,
    start_time,
    end_time,
    exclude_appointment_id: int | None = None,
) -> None:
    """Reject invalid or overlapping BOOKED intervals for a resource/date.

    Uses the same half-open interval semantics as the availability check:
    ``[start, end)``. Overnight intervals (``end <= start`` on the same
    calendar date) are rejected because the stored representation cannot
    express them safely.
    """
    window_start = datetime.combine(appointment_date, start_time)
    window_end = datetime.combine(appointment_date, end_time)
    if window_end <= window_start:
        raise HTTPException(
            status_code=400,
            detail="Appointment end time must be after its start time.",
        )

    conflicts_query = db.query(Appointment).filter(
        Appointment.business_id == business_id,
        Appointment.resource_id == resource_id,
        Appointment.appointment_date == appointment_date,
        Appointment.status == "BOOKED",
    )
    if exclude_appointment_id is not None:
        conflicts_query = conflicts_query.filter(
            Appointment.id != exclude_appointment_id
        )

    for existing in conflicts_query.all():
        existing_start = datetime.combine(
            appointment_date, existing.start_time
        )
        existing_end = datetime.combine(
            appointment_date, existing.end_time
        )
        if existing_end <= existing_start:
            continue
        if window_start < existing_end and window_end > existing_start:
            raise HTTPException(
                status_code=409,
                detail="The selected time is not available.",
            )
