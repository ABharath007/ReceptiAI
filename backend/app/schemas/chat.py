from pydantic import BaseModel, ConfigDict


class ChatRequest(BaseModel):
    business_slug: str
    message: str

    model_config = ConfigDict(extra="forbid")


class ChatResponse(BaseModel):
    response: str


class PublicConversationMessage(BaseModel):
    sender: str
    message: str
    sequence_no: int


class ConversationHistoryResponse(BaseModel):
    messages: list[PublicConversationMessage]
