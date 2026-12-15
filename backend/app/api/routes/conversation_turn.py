from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.dependencies import assert_business_access, get_current_user
from app.database.database import get_db
from app.models.conversation_turn import ConversationTurn
from app.models.user import User
from app.services.conversation_tool_operation_service import (
    resolve_turn_operation_reconciliation,
)


router = APIRouter(
    prefix="/conversation-turns",
    tags=["Conversation Turns"],
)


class TurnReconciliationRequest(BaseModel):
    confirm_no_business_effect: bool = False


@router.post("/{turn_id}/reconcile")
def reconcile_conversation_turn(
    turn_id: str,
    payload: TurnReconciliationRequest | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Resolve a terminally failed turn's unfinished tool operations.

    Staff-only escape hatch for turns failed with
    ``execution_outcome_unknown``. Read-only and safely pending
    operations resolve automatically; mutating operations that cannot
    be reconciled against business state require
    ``confirm_no_business_effect`` after manual verification.
    """
    turn = db.get(ConversationTurn, turn_id)
    if turn is None:
        raise HTTPException(status_code=404, detail="Conversation turn not found.")
    assert_business_access(
        db, user_id=current_user.id, business_id=turn.business_id
    )
    return resolve_turn_operation_reconciliation(
        db,
        business_id=turn.business_id,
        turn_id=turn.id,
        resolved_by=f"user:{current_user.id}",
        confirm_no_business_effect=bool(
            payload and payload.confirm_no_business_effect
        ),
    )
