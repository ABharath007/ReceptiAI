from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.database.database import get_db
from app.api.dependencies import assert_business_access, get_user_business_ids, get_current_user

from app.models.conversation_message import ConversationMessage
from app.models.conversation_session import ConversationSession

from app.schemas.conversation_message import (
    ConversationMessageCreate,
    ConversationMessageUpdate,
    ConversationMessageResponse
)
from app.models.user import User

router = APIRouter(
    prefix="/conversation-messages",
    tags=["Conversation Messages"]
)

@router.post(
    "/",
    response_model=ConversationMessageResponse
)
def create_message(
    message_data: ConversationMessageCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):

    session = (
        db.query(ConversationSession)
        .filter(
            ConversationSession.id == message_data.session_id
        )
        .first()
    )

    if not session:
        raise HTTPException(
            status_code=404,
            detail="Conversation session not found"
        )

    assert_business_access(db, user_id=current_user.id, business_id=session.business_id)

    message = ConversationMessage(
        session_id=message_data.session_id,
        sender=message_data.sender,
        message=message_data.message
    )

    db.add(message)
    db.commit()
    db.refresh(message)
    
    return message

@router.get(
    "/",
    response_model=list[ConversationMessageResponse]
)
def get_messages(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    business_ids = get_user_business_ids(db, current_user.id)
    return (
        db.query(ConversationMessage)
        .join(ConversationSession, ConversationSession.id == ConversationMessage.session_id)
        .filter(ConversationSession.business_id.in_(business_ids))
        .all()
    )
    
@router.get(
    "/{message_id}",
    response_model=ConversationMessageResponse
)
def get_message(
    message_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):

    message = (
        db.query(ConversationMessage)
        .join(ConversationSession, ConversationSession.id == ConversationMessage.session_id)
        .filter(
            ConversationMessage.id == message_id
        )
        .first()
    )

    if not message:
        raise HTTPException(
            status_code=404,
            detail="Message not found"
        )

    session = db.query(ConversationSession).filter(
        ConversationSession.id == message.session_id
    ).first()
    assert_business_access(db, user_id=current_user.id, business_id=session.business_id)

    return message

@router.put(
    "/{message_id}",
    response_model=ConversationMessageResponse
)
def update_message(
    message_id: int,
    message_data: ConversationMessageUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):

    message = (
        db.query(ConversationMessage)
        .filter(
            ConversationMessage.id == message_id
        )
        .first()
    )

    if not message:
        raise HTTPException(
            status_code=404,
            detail="Message not found"
        )

    old_session = db.query(ConversationSession).filter(
        ConversationSession.id == message.session_id
    ).first()
    new_session = db.query(ConversationSession).filter(
        ConversationSession.id == message_data.session_id
    ).first()
    if not new_session:
        raise HTTPException(status_code=404, detail="Conversation session not found")
    assert_business_access(db, user_id=current_user.id, business_id=old_session.business_id)
    assert_business_access(db, user_id=current_user.id, business_id=new_session.business_id)

    message.session_id = message_data.session_id
    message.sender = message_data.sender
    message.message = message_data.message

    db.commit()
    db.refresh(message)

    return message

@router.delete(
    "/{message_id}"
)
def delete_message(
    message_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):

    message = (
        db.query(ConversationMessage)
        .filter(
            ConversationMessage.id == message_id
        )
        .first()
    )

    if not message:
        raise HTTPException(
            status_code=404,
            detail="Message not found"
        )

    session = db.query(ConversationSession).filter(
        ConversationSession.id == message.session_id
    ).first()
    assert_business_access(db, user_id=current_user.id, business_id=session.business_id)

    db.delete(message)
    db.commit()

    return {
        "message": "Message deleted successfully"
    }
