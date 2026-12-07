from pydantic import BaseModel, ConfigDict


class ChatRequest(BaseModel):
    business_slug: str
    message: str

    model_config = ConfigDict(extra="forbid")


class ChatResponse(BaseModel):
    response: str
