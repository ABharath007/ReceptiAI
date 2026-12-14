from datetime import date, time, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.appointment import Appointment
from app.models.customer import Customer
from app.models.resource import Resource

from app.services.appointment_concurrency import (
    lock_resource_for_update,
    lock_resources_for_update,
    validate_appointment_window,
)
from app.services.scheduling_service import get_available_slots
from app.services.status_history_service import create_status_history


def get_customer_appointments(
    db: Session,
    business_id: int,
    customer_id: int,
):
    appointments = (
        db.query(Appointment)
        .filter(
            Appointment.business_id == business_id,
            Appointment.customer_id == customer_id,
        )
        .order_by(
            Appointment.appointment_date.asc(),
            Appointment.start_time.asc(),
        )
        .all()
    )

    return appointments


def get_customer_appointment(
    db: Session,
    business_id: int,
    customer_id: int,
    appointment_id: int,
    for_update: bool = False,
):
    query = (
        db.query(Appointment)
        .filter(
            Appointment.id == appointment_id,
            Appointment.business_id == business_id,
            Appointment.customer_id == customer_id,
        )
    )
    if for_update:
        query = query.with_for_update()
    appointment = query.first()

    if not appointment:
        raise HTTPException(
            status_code=404,
            detail="Appointment not found"
        )

    return appointment


def cancel_customer_appointment(
    db: Session,
    business_id: int,
    customer_id: int,
    appointment_id: int,
    commit: bool = True,
):
    appointment = get_customer_appointment(
        db=db,
        business_id=business_id,
        customer_id=customer_id,
        appointment_id=appointment_id,
        for_update=True,
    )

    if appointment.status != "BOOKED":
        raise HTTPException(
            status_code=400,
            detail=(
                f"Appointment cannot be cancelled because "
                f"its current status is {appointment.status}."
            )
        )

    appointment.status = "CANCELLED"

    create_status_history(
        db=db,
        appointment_id=appointment.id,
        old_status="BOOKED",
        new_status="CANCELLED",
    )

    if commit:
        db.commit()
        db.refresh(appointment)
    else:
        db.flush()

    return appointment


def reschedule_customer_appointment(
    db: Session,
    business_id: int,
    customer_id: int,
    appointment_id: int,
    new_date: date,
    new_start_time: time,
    commit: bool = True,
):
    # Discover the resource without a lock, then acquire locks in the
    # canonical order (resource -> appointment) used by every schedule
    # mutation path to avoid deadlocks.
    discovered = get_customer_appointment(
        db=db,
        business_id=business_id,
        customer_id=customer_id,
        appointment_id=appointment_id,
    )
    locked_resource = lock_resource_for_update(
        db,
        resource_id=discovered.resource_id,
        business_id=business_id,
    )

    appointment = get_customer_appointment(
        db=db,
        business_id=business_id,
        customer_id=customer_id,
        appointment_id=appointment_id,
        for_update=True,
    )
    if appointment.resource_id != locked_resource.id:
        raise HTTPException(
            status_code=409,
            detail="Appointment changed concurrently; retry the request.",
        )

    if appointment.status != "BOOKED":
        raise HTTPException(
            status_code=400,
            detail=(
                f"Appointment cannot be rescheduled because "
                f"its current status is {appointment.status}."
            )
        )

    old_start = datetime.combine(
        appointment.appointment_date,
        appointment.start_time,
    )

    old_end = datetime.combine(
        appointment.appointment_date,
        appointment.end_time,
    )

    appointment_duration = old_end - old_start

    duration_minutes = int(
        appointment_duration.total_seconds() / 60
    )

    available_slots = get_available_slots(
        db=db,
        resource_id=appointment.resource_id,
        appointment_date=new_date,
        duration_minutes=duration_minutes,
        exclude_appointment_id=appointment.id,
        business_id=business_id,
    )

    if new_start_time not in available_slots:
        raise HTTPException(
            status_code=409,
            detail="The selected time is not available."
        )

    new_start_datetime = datetime.combine(
        new_date,
        new_start_time,
    )

    new_end_datetime = (
        new_start_datetime + appointment_duration
    )

    appointment.appointment_date = new_date
    appointment.start_time = new_start_time
    appointment.end_time = new_end_datetime.time()

    if commit:
        db.commit()
        db.refresh(appointment)
    else:
        db.flush()

    return appointment


def admin_update_appointment(
    db: Session,
    *,
    appointment_id: int,
    business_id: int,
    customer_id: int,
    resource_id: int,
    appointment_date: date,
    start_time: time,
    end_time: time,
    status: str,
    special_notes: str | None = None,
    commit: bool = True,
):
    """Apply an admin schedule/status mutation under concurrency protection.

    Resources are locked in ascending id order before the appointment row so
    every schedule mutation path shares one lock ordering. When the resulting
    status is BOOKED and the schedule or status actually changes, the new
    window is validated against existing BOOKED appointments.
    """
    appointment = (
        db.query(Appointment)
        .filter(Appointment.id == appointment_id)
        .first()
    )
    if appointment is None:
        raise HTTPException(status_code=404, detail="Appointment not found")

    lock_resources_for_update(
        db,
        [appointment.resource_id, resource_id],
    )

    appointment = (
        db.query(Appointment)
        .with_for_update()
        .filter(Appointment.id == appointment_id)
        .first()
    )
    if appointment is None:
        raise HTTPException(status_code=404, detail="Appointment not found")

    customer = (
        db.query(Customer)
        .filter(
            Customer.id == customer_id,
            Customer.business_id == business_id,
        )
        .first()
    )
    if customer is None:
        raise HTTPException(status_code=404, detail="Customer not found")

    resource = (
        db.query(Resource)
        .filter(
            Resource.id == resource_id,
            Resource.business_id == business_id,
        )
        .first()
    )
    if resource is None:
        raise HTTPException(status_code=404, detail="Resource not found")

    schedule_changed = (
        appointment.resource_id != resource_id
        or appointment.appointment_date != appointment_date
        or appointment.start_time != start_time
        or appointment.end_time != end_time
    )
    status_changed = appointment.status != status

    if status == "BOOKED" and (schedule_changed or status_changed):
        validate_appointment_window(
            db,
            business_id=business_id,
            resource_id=resource_id,
            appointment_date=appointment_date,
            start_time=start_time,
            end_time=end_time,
            exclude_appointment_id=appointment.id,
        )
    if schedule_changed and end_time <= start_time:
        raise HTTPException(
            status_code=400,
            detail="Appointment end time must be after its start time.",
        )

    if status_changed:
        old_status = appointment.status
        appointment.status = status
        create_status_history(
            db=db,
            appointment_id=appointment.id,
            old_status=old_status,
            new_status=status,
        )

    appointment.business_id = business_id
    appointment.customer_id = customer_id
    appointment.resource_id = resource_id
    appointment.appointment_date = appointment_date
    appointment.start_time = start_time
    appointment.end_time = end_time
    appointment.special_notes = special_notes

    if commit:
        db.commit()
        db.refresh(appointment)
    else:
        db.flush()

    return appointment
