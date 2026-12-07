from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.business import Business
from app.models.business_membership import BusinessMembership
from app.models.user import User


def add_business_member(db: Session, *, business_id: int, user_id: int) -> BusinessMembership:
    business = db.scalar(select(Business).where(Business.id == business_id))
    if business is None:
        raise HTTPException(status_code=404, detail="Business not found.")

    user = db.scalar(select(User).where(User.id == user_id))
    if user is None:
        raise HTTPException(status_code=404, detail="User not found.")

    membership = db.get(BusinessMembership, (user_id, business_id))
    if membership is not None:
        return membership

    membership = BusinessMembership(user_id=user_id, business_id=business_id)
    db.add(membership)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        membership = db.get(BusinessMembership, (user_id, business_id))
        if membership is None:
            raise exc
        return membership
    db.refresh(membership)
    return membership
