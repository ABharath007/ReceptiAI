from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.ai.agent import invoke_agent
from app.schemas.chat import ChatRequest, ChatResponse
from app.database.database import get_db
from app.services.business_identity_service import resolve_public_business


router = APIRouter(prefix="/chat", tags=["AI Chat"])


@router.post("/", response_model=ChatResponse)
def chat(
    request: ChatRequest,
    db: Session = Depends(get_db)
):
    business = resolve_public_business(db, request.business_slug)
    result = invoke_agent(
        message=request.message,
        business_id=business.id,
        db=db,
    )

    # Public visitors cannot resume sessions until a separate conversation
    # access credential is introduced. Never return the internal session ID.
    return ChatResponse(response=result["response"])
