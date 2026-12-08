from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.resource_availability import ResourceAvailability
from app.models.appointment import Appointment
from app.models.resource_leave import ResourceLeave
from app.models.service import Service
from app.models.resource import Resource
from app.models.resource_service import ResourceService


def get_available_slots(
    db: Session,
    resource_id: int,
    appointment_date,
    service_id: int | None = None,
    duration_minutes: int | None = None,
    exclude_appointment_id: int | None = None,
    business_id: int | None = None,
):
    """Return available start times for a service on a specific date."""

    # The optional form remains for existing internal/admin callers; public
    # AI tools always supply trusted context and receive strict validation.
    if business_id is not None:
        resource = db.query(Resource).filter(
            Resource.id == resource_id,
            Resource.business_id == business_id,
            Resource.is_active == True,
        ).first()
        if resource is None:
            raise HTTPException(status_code=404, detail="Resource not found")

    if service_id is not None:
        service = (
            db.query(Service)
            .filter(
                Service.id == service_id,
                Service.is_active == True,
                *([Service.business_id == business_id] if business_id is not None else []),
            )
            .first()
        )

        if not service:
            raise HTTPException(
                status_code=404,
                detail="Service not found"
            )

        service_duration = timedelta(
            minutes=service.duration_minutes
        )
        if business_id is not None and not db.query(ResourceService.id).filter(
            ResourceService.resource_id == resource_id,
            ResourceService.service_id == service_id,
        ).first():
            raise HTTPException(status_code=409, detail="Resource does not provide this service")

    elif duration_minutes is not None:
        if duration_minutes <= 0:
            raise HTTPException(
                status_code=400,
                detail="Invalid appointment duration"
            )

        service_duration = timedelta(
            minutes=duration_minutes
        )

    else:
        raise HTTPException(
            status_code=400,
            detail="Either service_id or duration_minutes is required"
        )

    day_of_week = appointment_date.weekday()

    availability = (
        db.query(ResourceAvailability)
        .filter(
            ResourceAvailability.resource_id == resource_id,
            ResourceAvailability.day_of_week == day_of_week,
        )
        .first()
    )

    if not availability:
        return []

    leave = (
        db.query(ResourceLeave)
        .filter(
            ResourceLeave.resource_id == resource_id,
            ResourceLeave.start_date <= appointment_date,
            ResourceLeave.end_date >= appointment_date,
        )
        .first()
    )

    if leave:
        return []

    working_start = datetime.combine(
        appointment_date,
        availability.start_time,
    )

    working_end = datetime.combine(
        appointment_date,
        availability.end_time,
    )

    appointments_query = (
        db.query(Appointment)
        .filter(
            Appointment.resource_id == resource_id,
            Appointment.appointment_date == appointment_date,
            Appointment.status == "BOOKED",
        )
    )
    if business_id is not None:
        appointments_query = appointments_query.filter(Appointment.business_id == business_id)

    if exclude_appointment_id is not None:
        appointments_query = appointments_query.filter(
            Appointment.id != exclude_appointment_id
        )

    appointments = appointments_query.all()

    available_slots = []

    current_time = working_start

    while current_time + service_duration <= working_end:

        candidate_start = current_time
        candidate_end = current_time + service_duration

        has_conflict = False

        for appointment in appointments:

            existing_start = datetime.combine(
                appointment_date,
                appointment.start_time,
            )

            existing_end = datetime.combine(
                appointment_date,
                appointment.end_time,
            )

            if (
                candidate_start < existing_end
                and candidate_end > existing_start
            ):
                has_conflict = True
                break

        if not has_conflict:
            available_slots.append(candidate_start.time())

        current_time += timedelta(
            minutes=availability.slot_duration
        )

    return available_slots

def get_available_days(
    db: Session,
    resource_id: int,
    service_id: int,
    start_date,
    end_date,
    preferred_time=None,
    excluded_weekdays: list[int] | None = None,
    business_id: int | None = None,
):
    """Return dates and available slots within a date range."""

    if start_date > end_date:
        raise HTTPException(
            status_code=400,
            detail="Start date cannot be after end date"
        )

    results = []

    current_date = start_date
    excluded_weekdays = set(excluded_weekdays or [])

    while current_date <= end_date:

        if current_date.weekday() in excluded_weekdays:
            current_date += timedelta(days=1)
            continue

        slots = get_available_slots(
            db=db,
            resource_id=resource_id,
            service_id=service_id,
            appointment_date=current_date,
            business_id=business_id,
        )

        if preferred_time is not None:
            if preferred_time in slots:
                matching_slots = [preferred_time]
            else:
                matching_slots = []
        else:
            matching_slots = slots

        if matching_slots:
            results.append(
                {
                    "date": str(current_date),
                    "weekday": current_date.strftime("%A"),
                    "slots": [
                        str(slot)
                        for slot in matching_slots
                    ],
                }
            )

        current_date += timedelta(days=1)

    return results
