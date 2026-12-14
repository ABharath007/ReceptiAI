from datetime import date, time, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.appointment import Appointment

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


def update_appointment_status(
    db: Session,
    appointment_id: int,
    new_status: str,
):
    appointment = (
        db.query(Appointment)
        .filter(
            Appointment.id == appointment_id
        )
        .first()
    )

    if not appointment:
        raise HTTPException(
            status_code=404,
            detail="Appointment not found"
        )

    old_status = appointment.status

    if old_status == new_status:
        raise HTTPException(
            status_code=400,
            detail="Appointment is already in the desired status"
        )

    appointment.status = new_status

    create_status_history(
        db=db,
        appointment_id=appointment.id,
        old_status=old_status,
        new_status=new_status,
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
