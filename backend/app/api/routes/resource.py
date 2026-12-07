from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.database.database import get_db
from app.api.dependencies import assert_business_access, get_user_business_ids, get_current_user
from app.models.resource import Resource
from app.models.business import Business
from app.models.user import User
from app.schemas.resource import (
    ResourceCreate,
    ResourceUpdate,
    ResourceResponse
)

router = APIRouter(
    prefix="/resources",
    tags=["Resources"]
)

@router.post("/", response_model=ResourceResponse)
def create_resource(
    resource: ResourceCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    assert_business_access(db, user_id=current_user.id, business_id=resource.business_id)
    business = db.query(Business).filter(Business.id == resource.business_id).first()
    if not business:
        raise HTTPException(status_code=404,detail="Business not found")
    new_resource = Resource(
        business_id=resource.business_id,
        name=resource.name,
        resource_type=resource.resource_type,
        bio=resource.bio,
        experience_years=resource.experience_years
    )

    db.add(new_resource)
    db.commit()
    db.refresh(new_resource)

    return new_resource

@router.get("/", response_model=list[ResourceResponse])
def get_resources(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    business_ids = get_user_business_ids(db, current_user.id)
    return db.query(Resource).filter(Resource.business_id.in_(business_ids)).all()

@router.get("/{resource_id}", response_model=ResourceResponse)
def get_resource(
    resource_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    resource = (
        db.query(Resource)
        .filter(Resource.id == resource_id)
        .first()
    )

    if not resource:
        raise HTTPException(
            status_code=404,
            detail="Resource not found"
        )

    assert_business_access(db, user_id=current_user.id, business_id=resource.business_id)

    return resource

@router.put("/{resource_id}", response_model=ResourceResponse)
def update_resource(
    resource_id: int,
    resource_data: ResourceUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    resource = (
        db.query(Resource)
        .filter(Resource.id == resource_id)
        .first()
    )

    if not resource:
        raise HTTPException(
            status_code=404,
            detail="Resource not found"
        )
    assert_business_access(db, user_id=current_user.id, business_id=resource.business_id)
    assert_business_access(db, user_id=current_user.id, business_id=resource_data.business_id)
    resource.business_id = resource_data.business_id
    resource.name = resource_data.name
    resource.resource_type = resource_data.resource_type
    resource.bio = resource_data.bio
    resource.experience_years = resource_data.experience_years
    resource.is_active = resource_data.is_active

    db.commit()
    db.refresh(resource)

    return resource

@router.delete("/{resource_id}")
def delete_resource(
    resource_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    resource = (
        db.query(Resource)
        .filter(Resource.id == resource_id)
        .first()
    )

    if not resource:
        raise HTTPException(
            status_code=404,
            detail="Resource not found"
        )

    assert_business_access(db, user_id=current_user.id, business_id=resource.business_id)

    db.delete(resource)
    db.commit()

    return {
        "message": "Resource deleted successfully"
    }
