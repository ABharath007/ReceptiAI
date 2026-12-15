"""Staff-facing CRUD for conversation summaries.

Integration status: summaries are stored per session and manageable via
this API, but the agent pipeline does not read them — history is always
rebuilt from ``conversation_messages`` via ``decode_history``. There is
no automatic summarization job.
"""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.database.database import get_db
from app.api.dependencies import assert_business_access, get_user_business_ids, get_current_user

from app.models.conversation_summary import ConversationSummary
from app.models.conversation_session import ConversationSession
from app.models.user import User

from app.schemas.conversation_summary import (
    ConversationSummaryCreate,
    ConversationSummaryUpdate,
    ConversationSummaryResponse
)

router = APIRouter(
    prefix="/conversation-summaries",
    tags=["Conversation Summaries"]
)

@router.post(
    "/",
    response_model=ConversationSummaryResponse
)
def create_summary(
    summary_data: ConversationSummaryCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):

    session = (
        db.query(ConversationSession)
        .filter(
            ConversationSession.id == summary_data.session_id
        )
        .first()
    )

    if not session:
        raise HTTPException(
            status_code=404,
            detail="Conversation session not found"
        )

    assert_business_access(db, user_id=current_user.id, business_id=session.business_id)

    summary = ConversationSummary(
        session_id=summary_data.session_id,
        summary=summary_data.summary
    )

    db.add(summary)
    db.commit()
    db.refresh(summary)

    return summary

@router.get(
    "/",
    response_model=list[ConversationSummaryResponse]
)
def get_summaries(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    business_ids = get_user_business_ids(db, current_user.id)
    return (
        db.query(ConversationSummary)
        .join(ConversationSession, ConversationSession.id == ConversationSummary.session_id)
        .filter(ConversationSession.business_id.in_(business_ids))
        .all()
    )
    
@router.get(
    "/{summary_id}",
    response_model=ConversationSummaryResponse
)
def get_summary(
    summary_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):

    summary = (
        db.query(ConversationSummary)
        .filter(
            ConversationSummary.id == summary_id
        )
        .first()
    )

    if not summary:
        raise HTTPException(
            status_code=404,
            detail="Summary not found"
        )

    session = db.query(ConversationSession).filter(
        ConversationSession.id == summary.session_id
    ).first()
    assert_business_access(db, user_id=current_user.id, business_id=session.business_id)

    return summary

@router.put(
    "/{summary_id}",
    response_model=ConversationSummaryResponse
)
def update_summary(
    summary_id: int,
    summary_data: ConversationSummaryUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):

    summary = (
        db.query(ConversationSummary)
        .filter(
            ConversationSummary.id == summary_id
        )
        .first()
    )

    if not summary:
        raise HTTPException(
            status_code=404,
            detail="Summary not found"
        )

    old_session = db.query(ConversationSession).filter(
        ConversationSession.id == summary.session_id
    ).first()
    new_session = db.query(ConversationSession).filter(
        ConversationSession.id == summary_data.session_id
    ).first()
    if not new_session:
        raise HTTPException(status_code=404, detail="Conversation session not found")
    assert_business_access(db, user_id=current_user.id, business_id=old_session.business_id)
    assert_business_access(db, user_id=current_user.id, business_id=new_session.business_id)

    summary.session_id = summary_data.session_id
    summary.summary = summary_data.summary

    db.commit()
    db.refresh(summary)

    return summary

@router.delete(
    "/{summary_id}"
)
def delete_summary(
    summary_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):

    summary = (
        db.query(ConversationSummary)
        .filter(
            ConversationSummary.id == summary_id
        )
        .first()
    )

    if not summary:
        raise HTTPException(
            status_code=404,
            detail="Summary not found"
        )

    session = db.query(ConversationSession).filter(
        ConversationSession.id == summary.session_id
    ).first()
    assert_business_access(db, user_id=current_user.id, business_id=session.business_id)

    db.delete(summary)
    db.commit()

    return {
        "message": "Summary deleted successfully"
    }
