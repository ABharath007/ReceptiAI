from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.dependencies import get_current_user, require_business_membership
from app.database.database import get_db
from app.models.business import Business
from app.models.business_membership import BusinessMembership
from app.models.user import User
from app.schemas.business import (
    BusinessCreate,
    BusinessResponse,
    BusinessUpdate,
    PublicBusinessResponse,
)
from app.services.business_identity_service import (
    create_business_for_user,
    resolve_public_business,
)


router = APIRouter(prefix="/businesses", tags=["businesses"])


@router.post("/", response_model=BusinessResponse, status_code=201)
def create_business(
    business: BusinessCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return create_business_for_user(
        db,
        owner_user_id=current_user.id,
        name=business.name,
        industry=business.industry,
        phone=business.phone,
        email=str(business.email),
        address=business.address,
        requested_slug=business.slug,
    )


@router.get("/public/{slug}", response_model=PublicBusinessResponse)
def get_public_business(slug: str, db: Session = Depends(get_db)):
    business = resolve_public_business(db, slug)
    return {
        "slug": business.public_slug,
        "name": business.name,
        "industry": business.industry,
    }


@router.get("/", response_model=list[BusinessResponse])
def get_businesses(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return db.scalars(
        select(Business)
        .join(BusinessMembership, BusinessMembership.business_id == Business.id)
        .where(BusinessMembership.user_id == current_user.id)
        .order_by(Business.id)
    ).all()


@router.get("/{business_id}", response_model=BusinessResponse)
def get_business(
    business: Business = Depends(require_business_membership),
):
    return business


@router.put("/{business_id}", response_model=BusinessResponse)
def update_business(
    business_data: BusinessUpdate,
    business: Business = Depends(require_business_membership),
    db: Session = Depends(get_db),
):
    business.name = business_data.name
    business.industry = business_data.industry
    business.phone = business_data.phone
    business.email = str(business_data.email)
    business.address = business_data.address

    db.commit()
    db.refresh(business)
    return business


@router.delete("/{business_id}")
def delete_business(
    business: Business = Depends(require_business_membership),
    db: Session = Depends(get_db),
):
    db.delete(business)
    db.commit()
    return {"detail": "Business deleted successfully"}
