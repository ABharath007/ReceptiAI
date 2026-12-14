from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.database.database import get_db
from app.api.dependencies import assert_business_access, get_user_business_ids, get_current_user

from app.models.appointment import Appointment
from app.models.user import User

from app.schemas.appointment import (
    AppointmentCreate,
    AppointmentUpdate,
    AppointmentResponse
)
from app.services.booking_service import create_booking
from app.services.appointment_service import admin_update_appointment

router = APIRouter(
    prefix="/appointments",
    tags=["Appointments"]
)

@router.post(
    "/",
    response_model=AppointmentResponse
)
def create_appointment(
    appointment: AppointmentCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)):

    assert_business_access(db, user_id=current_user.id, business_id=appointment.business_id)

    return create_booking(
    db=db,
    business_id=appointment.business_id,
    customer_id=appointment.customer_id,
    resource_id=appointment.resource_id,
    appointment_date=appointment.appointment_date,
    start_time=appointment.start_time,
    end_time=appointment.end_time,
    special_notes=appointment.special_notes
)

@router.get(
    "/",
    response_model=list[AppointmentResponse]
)
def get_appointments(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    business_ids = get_user_business_ids(db, current_user.id)
    return db.query(Appointment).filter(Appointment.business_id.in_(business_ids)).all()
    
@router.get(
    "/{appointment_id}",
    response_model=AppointmentResponse
)
def get_appointment(
    appointment_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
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

    assert_business_access(db, user_id=current_user.id, business_id=appointment.business_id)

    return appointment

@router.put(
    "/{appointment_id}",
    response_model=AppointmentResponse
)
def update_appointment(
    appointment_id: int,
    appointment_data: AppointmentUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    existing = (
        db.query(Appointment)
        .filter(Appointment.id == appointment_id)
        .first()
    )

    if not existing:
        raise HTTPException(
            status_code=404,
            detail="Appointment not found"
        )
    assert_business_access(db, user_id=current_user.id, business_id=existing.business_id)
    assert_business_access(db, user_id=current_user.id, business_id=appointment_data.business_id)

    return admin_update_appointment(
        db,
        appointment_id=appointment_id,
        business_id=appointment_data.business_id,
        customer_id=appointment_data.customer_id,
        resource_id=appointment_data.resource_id,
        appointment_date=appointment_data.appointment_date,
        start_time=appointment_data.start_time,
        end_time=appointment_data.end_time,
        status=appointment_data.status,
        special_notes=appointment_data.special_notes,
    )

@router.delete(
    "/{appointment_id}"
)
def delete_appointment(
    appointment_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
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

    assert_business_access(db, user_id=current_user.id, business_id=appointment.business_id)

    db.delete(appointment)
    db.commit()

    return {
        "message": "Appointment deleted successfully"
    }
