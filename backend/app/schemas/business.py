from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator
from datetime import datetime

from app.services.business_identity_service import normalize_business_slug

class BusinessCreate(BaseModel):
    name: str
    industry: str
    phone : str
    email: EmailStr
    address: str | None = None
    slug: str | None = Field(
        default=None,
        description=(
            "Provisional business identifier. Only a trusted operator can assign "
            "the public slug after business verification."
        ),
    )

    model_config = ConfigDict(extra="forbid")

    @field_validator("slug")
    @classmethod
    def normalize_slug(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return normalize_business_slug(value)
    
class BusinessResponse(BaseModel):
    id : int
    slug: str
    public_slug: str | None = None
    name: str
    industry: str
    phone : str
    email: EmailStr
    address: str | None = None
    verification_status: str
    created_at: datetime
    
    model_config = ConfigDict(from_attributes=True)


class PublicBusinessResponse(BaseModel):
    slug: str
    name: str
    industry: str
        
class BusinessUpdate(BaseModel):
    name:str
    industry:str
    phone : str
    email: EmailStr
    address: str | None = None
