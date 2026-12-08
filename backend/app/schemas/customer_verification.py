from pydantic import BaseModel, ConfigDict


class OtpRequest(BaseModel):
    phone: str
    model_config = ConfigDict(extra="forbid")


class OtpVerifyRequest(OtpRequest):
    code: str


class OtpStatusResponse(BaseModel):
    message: str
