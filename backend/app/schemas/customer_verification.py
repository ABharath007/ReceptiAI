from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class OtpRequest(BaseModel):
    phone: str
    model_config = ConfigDict(extra="forbid")


class OtpVerifyRequest(OtpRequest):
    code: str


class OtpStatusResponse(BaseModel):
    message: str


class WidgetVerificationStartResponse(BaseModel):
    transaction_id: str
    expires_at: datetime
    message: str


class WidgetVerificationCompleteRequest(BaseModel):
    transaction_id: str = Field(min_length=1, max_length=128)
    access_token: str = Field(min_length=1, max_length=8192)
    model_config = ConfigDict(extra="forbid")


class WidgetVerificationCompleteResponse(BaseModel):
    message: str
