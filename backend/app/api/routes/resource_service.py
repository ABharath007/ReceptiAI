from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.database.database import get_db
from app.api.dependencies import assert_business_access, get_user_business_ids, get_current_user

from app.models.resource_service import ResourceService
from app.models.resource import Resource
from app.models.service import Service
from app.models.user import User

from app.schemas.resource_service import (
    ResourceServiceCreate,
    ResourceServiceUpdate,
    ResourceServiceResponse
)

router = APIRouter(
    prefix="/resource-services",
    tags=["Resource Services"]
)


@router.post(
    "/",
    response_model=ResourceServiceResponse
)
def create_resource_service(
    resource_service: ResourceServiceCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):

    resource = db.query(Resource).filter(
        Resource.id == resource_service.resource_id
    ).first()

    if not resource:
        raise HTTPException(
            status_code=404,
            detail="Resource not found"
        )

    service = db.query(Service).filter(
        Service.id == resource_service.service_id
    ).first()

    if not service:
        raise HTTPException(
            status_code=404,
            detail="Service not found"
        )

    assert_business_access(db, user_id=current_user.id, business_id=resource.business_id)
    assert_business_access(db, user_id=current_user.id, business_id=service.business_id)
    if resource.business_id != service.business_id:
        raise HTTPException(status_code=400, detail="Resource and service must belong to the same business.")

    existing = db.query(ResourceService).filter(
        ResourceService.resource_id == resource_service.resource_id,
        ResourceService.service_id == resource_service.service_id
    ).first()

    if existing:
        raise HTTPException(
            status_code=409,
            detail="Resource is already mapped to this service"
        )

    new_mapping = ResourceService(
        resource_id=resource_service.resource_id,
        service_id=resource_service.service_id
    )

    db.add(new_mapping)
    db.commit()
    db.refresh(new_mapping)

    return new_mapping


@router.get(
    "/",
    response_model=list[ResourceServiceResponse]
)
def get_resource_services(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    business_ids = get_user_business_ids(db, current_user.id)
    return (
        db.query(ResourceService)
        .join(Resource, Resource.id == ResourceService.resource_id)
        .join(Service, Service.id == ResourceService.service_id)
        .filter(Resource.business_id.in_(business_ids), Service.business_id == Resource.business_id)
        .all()
    )


@router.get(
    "/{mapping_id}",
    response_model=ResourceServiceResponse
)
def get_resource_service(
    mapping_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):

    mapping = db.query(ResourceService).filter(
        ResourceService.id == mapping_id
    ).first()

    if not mapping:
        raise HTTPException(
            status_code=404,
            detail="Mapping not found"
        )

    resource = db.query(Resource).filter(Resource.id == mapping.resource_id).first()
    service = db.query(Service).filter(Service.id == mapping.service_id).first()
    if not resource or not service or resource.business_id != service.business_id:
        raise HTTPException(status_code=404, detail="Mapping not found")
    assert_business_access(db, user_id=current_user.id, business_id=resource.business_id)

    return mapping


@router.put(
    "/{mapping_id}",
    response_model=ResourceServiceResponse
)
def update_resource_service(
    mapping_id: int,
    mapping_data: ResourceServiceUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):

    mapping = db.query(ResourceService).filter(
        ResourceService.id == mapping_id
    ).first()

    if not mapping:
        raise HTTPException(
            status_code=404,
            detail="Mapping not found"
        )

    old_resource = db.query(Resource).filter(Resource.id == mapping.resource_id).first()
    old_service = db.query(Service).filter(Service.id == mapping.service_id).first()
    new_resource = db.query(Resource).filter(Resource.id == mapping_data.resource_id).first()
    new_service = db.query(Service).filter(Service.id == mapping_data.service_id).first()
    if not old_resource or not old_service or not new_resource or not new_service:
        raise HTTPException(status_code=404, detail="Resource or service not found")
    for business_id in {old_resource.business_id, old_service.business_id, new_resource.business_id, new_service.business_id}:
        assert_business_access(db, user_id=current_user.id, business_id=business_id)
    if new_resource.business_id != new_service.business_id:
        raise HTTPException(status_code=400, detail="Resource and service must belong to the same business.")

    mapping.resource_id = mapping_data.resource_id
    mapping.service_id = mapping_data.service_id

    db.commit()
    db.refresh(mapping)

    return mapping


@router.delete(
    "/{mapping_id}"
)
def delete_resource_service(
    mapping_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):

    mapping = db.query(ResourceService).filter(
        ResourceService.id == mapping_id
    ).first()

    if not mapping:
        raise HTTPException(
            status_code=404,
            detail="Mapping not found"
        )

    resource = db.query(Resource).filter(Resource.id == mapping.resource_id).first()
    service = db.query(Service).filter(Service.id == mapping.service_id).first()
    if not resource or not service or resource.business_id != service.business_id:
        raise HTTPException(status_code=404, detail="Mapping not found")
    assert_business_access(db, user_id=current_user.id, business_id=resource.business_id)

    db.delete(mapping)
    db.commit()

    return {
        "message": "Mapping deleted successfully"
    }
