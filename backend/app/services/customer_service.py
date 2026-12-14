from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.business import Business
from app.models.customer import Customer
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from datetime import datetime, timezone


def validate_business(
    db: Session,
    business_id: int
):
    business = (
        db.query(Business)
        .filter(Business.id == business_id)
        .first()
    )

    if not business:
        raise HTTPException(
            status_code=404,
            detail="Business not found"
        )

    return business

def get_customer_by_phone(
    db: Session,
    business_id: int,
    phone: str
):
    validate_business(db, business_id)

    customer = (
        db.query(Customer)
        .filter(
            Customer.business_id == business_id,
            Customer.phone == phone
        )
        .first()
    )

    return customer

def create_customer_if_not_exists(
    db: Session,
    business_id: int,
    name: str,
    phone: str,
    email: str | None = None
):
    validate_business(db, business_id)

    customer = get_customer_by_phone(
        db,
        business_id,
        phone
    )

    if customer:
        return customer

    customer = Customer(
        business_id=business_id,
        name=name,
        phone=phone,
        email=email
    )

    db.add(customer)
    db.commit()
    db.refresh(customer)

    return customer


def create_or_attach_verified_customer(
    db: Session,
    *,
    business_id: int,
    session_id: int,
    name: str,
    phone: str,
    email: str | None,
    verified_phone_hash: str,
    commit: bool = True,
):
    """Atomically create/find a verified phone identity and attach it to its session."""
    from app.models.conversation_session import ConversationSession

    try:
        session = db.scalar(select(ConversationSession).where(
            ConversationSession.id == session_id,
            ConversationSession.business_id == business_id,
            ConversationSession.status == "active",
            ConversationSession.verified_phone_hash == verified_phone_hash,
            ConversationSession.customer_verified_at.is_not(None),
            ConversationSession.expires_at > datetime.now(timezone.utc),
        ).with_for_update())
        if session is None:
            raise HTTPException(status_code=403, detail="Customer verification is required.")
        customer = db.scalar(select(Customer).where(
            Customer.business_id == business_id,
            Customer.phone == phone,
        ).with_for_update())
        if customer is None:
            customer = Customer(business_id=business_id, name=name, phone=phone, email=email)
            db.add(customer)
            try:
                with db.begin_nested():
                    db.flush()
            except IntegrityError:
                customer = db.scalar(select(Customer).where(
                    Customer.business_id == business_id,
                    Customer.phone == phone,
                ).with_for_update())
                if customer is None:
                    raise HTTPException(
                        status_code=409,
                        detail="Customer record could not be saved. Retry the request.",
                    )
        if session.customer_id not in (None, customer.id):
            raise HTTPException(status_code=403, detail="Customer verification is required.")
        session.customer_id = customer.id
        if commit:
            db.commit()
            db.refresh(customer)
        else:
            db.flush()
        return customer
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Customer record could not be saved. Retry the request.") from exc
    except Exception:
        db.rollback()
        raise

def get_customer(
    db: Session,
    business_id: int,
    customer_id: int
):
    validate_business(db, business_id)

    customer = (
        db.query(Customer)
        .filter(
            Customer.id == customer_id,
            Customer.business_id == business_id
        )
        .first()
    )

    if not customer:
        raise HTTPException(
            status_code=404,
            detail="Customer not found"
        )

    return customer
