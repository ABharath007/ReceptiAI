from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.database.database import get_db
from app.api.dependencies import assert_business_access, get_user_business_ids, get_current_user

from app.models.appointment import Appointment
from app.models.business import Business
from app.models.customer import Customer
from app.models.resource import Resource
from app.models.user import User

from app.schemas.appointment import (
    AppointmentCreate,
    AppointmentUpdate,
    AppointmentResponse
)
from app.services.booking_service import create_booking
from app.services.appointment_service import update_appointment_status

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
    appointment = (
        db.query(Appointment)
        .with_for_update()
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
    assert_business_access(db, user_id=current_user.id, business_id=appointment_data.business_id)

    customer = (
        db.query(Customer)
        .with_for_update()
        .filter(
            Customer.id == appointment_data.customer_id,
            Customer.business_id == appointment_data.business_id,
        )
        .first()
    )
    if customer is None:
        raise HTTPException(status_code=404, detail="Customer not found")

    resource = (
        db.query(Resource)
        .with_for_update()
        .filter(
            Resource.id == appointment_data.resource_id,
            Resource.business_id == appointment_data.business_id,
        )
        .first()
    )
    if resource is None:
        raise HTTPException(status_code=404, detail="Resource not found")

    if appointment.status != appointment_data.status:
        appointment = update_appointment_status(db=db, appointment_id=appointment_id, new_status=appointment_data.status)

    appointment.business_id = appointment_data.business_id
    appointment.customer_id = appointment_data.customer_id
    appointment.resource_id = appointment_data.resource_id
    appointment.appointment_date = appointment_data.appointment_date
    appointment.start_time = appointment_data.start_time
    appointment.end_time = appointment_data.end_time
    appointment.status = appointment_data.status
    appointment.special_notes = appointment_data.special_notes

    try:
        db.commit()
    except Exception:
        db.rollback()
        raise
    db.refresh(appointment)

    return appointment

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
