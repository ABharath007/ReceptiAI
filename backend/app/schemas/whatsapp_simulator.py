from pydantic import BaseModel, ConfigDict, Field


class WhatsAppSimInboundRequest(BaseModel):
    business_id: int = Field(gt=0)
    from_phone: str
    text: str = Field(min_length=1, max_length=4096)
    provider_message_id: str | None = Field(default=None, max_length=255)

    model_config = ConfigDict(extra="forbid")


class WhatsAppSimInboundResponse(BaseModel):
    response: str
    replayed: bool = False
