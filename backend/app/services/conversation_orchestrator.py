from dataclasses import dataclass
import logging

from fastapi import HTTPException
from langchain_core.messages import AIMessage, HumanMessage
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.ai.agent import AgentExecutionResult, invoke_agent
from app.ai.context import AgentContext
from app.ai.context_manager import reset_context, set_context
from app.ai.history_codec import decode_history, encode_messages
from app.ai.state import ReceptionState
from app.models.conversation_message import ConversationMessage
from app.models.conversation_session import ConversationSession
from app.services.conversation_service import (
    append_conversation_event,
    validate_conversation_session_for_turn,
)
from app.services.customer_memory_service import get_customer_memory
from app.services.conversation_turn_service import (
    ConversationTurnClaim,
    complete_conversation_turn,
    fail_conversation_turn,
    mark_conversation_turn_execution_started,
    run_with_turn_heartbeat,
)
from app.services.conversation_tool_operation_service import recover_pending_tool_operations


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ConversationTurnResult:
    response: str
    session_id: int


def orchestrate_conversation(
    db: Session,
    *,
    business_id: int,
    channel: str,
    session: ConversationSession,
    message: str,
    turn_claim: ConversationTurnClaim | None = None,
) -> ConversationTurnResult:
    """Coordinate one authorized conversation turn using transport-neutral context."""
    if session.business_id != business_id or session.channel != channel:
        raise HTTPException(status_code=404, detail="Conversation session not found.")
    if not isinstance(message, str) or not message.strip():
        raise HTTPException(status_code=422, detail="Conversation message is required.")

    execution_started = False
    try:
        active_session = validate_conversation_session_for_turn(
            db,
            session_id=session.id,
            business_id=business_id,
            channel=channel,
        )
        if turn_claim is not None and turn_claim.attempt_count > 1:
            db.rollback()
            recover_pending_tool_operations(db, turn_claim)
            active_session = validate_conversation_session_for_turn(
                db,
                session_id=session.id,
                business_id=business_id,
                channel=channel,
            )
        history = db.scalars(
            select(ConversationMessage).where(
                ConversationMessage.session_id == active_session.id
            )
        ).all()
        messages = decode_history(history)
        if turn_claim is None:
            messages.append(HumanMessage(content=message))

        customer_verified = bool(
            active_session.customer_verified_at is not None
            and active_session.verified_phone_hash
        )
        customer_id = (
            active_session.customer_id
            if customer_verified and active_session.customer_id is not None
            else None
        )
        customer_memory_summary = None
        customer_memory_preferences = None
        if customer_id is not None:
            try:
                memory = get_customer_memory(
                    db,
                    business_id=business_id,
                    customer_id=customer_id,
                )
                if memory is not None:
                    customer_memory_summary = memory.summary
                    customer_memory_preferences = dict(memory.preferences or {})
            except SQLAlchemyError as exc:
                db.rollback()
                logger.warning(
                    "Customer memory could not be loaded (%s); continuing without it.",
                    type(exc).__name__,
                )

        context = AgentContext(
            db=db,
            business_id=business_id,
            channel=channel,
            customer_id=customer_id,
            customer_phone=None,
            customer_verified=customer_verified,
            verified_phone_hash=(
                active_session.verified_phone_hash if customer_verified else None
            ),
            session_id=active_session.id,
            customer_memory_summary=customer_memory_summary,
            customer_memory_preferences=customer_memory_preferences,
            turn_claim=turn_claim,
            operation_session_factory=sessionmaker(
                bind=db.get_bind(),
                expire_on_commit=False,
            ),
        )
        state: ReceptionState = {
            "messages": messages,
            "business_id": business_id,
            "customer_id": context.customer_id,
            "customer_phone": context.customer_phone,
            "intent": None,
            "resource_id": None,
            "service_id": None,
            "appointment_date": None,
            "available_slots": None,
            "ticket_id": None,
            "session_id": active_session.id,
            "response": None,
            "tool_cycle_count": 0,
        }

        db.commit()
        if turn_claim is not None:
            mark_conversation_turn_execution_started(db, turn_claim)
            execution_started = True

        context_token = set_context(context)
        try:
            if turn_claim is None:
                agent_result: AgentExecutionResult = invoke_agent(state)
            else:
                agent_result = run_with_turn_heartbeat(
                    db,
                    turn_claim,
                    lambda: invoke_agent(state),
                )
        finally:
            reset_context(context_token)

        db.commit()
        if turn_claim is None:
            for event in encode_messages(
                [HumanMessage(content=message), AIMessage(content=agent_result.response)]
            ):
                append_conversation_event(
                    db,
                    business_id=business_id,
                    session_id=active_session.id,
                    **event,
                )
        else:
            complete_conversation_turn(
                db,
                turn_claim,
                response=agent_result.response,
            )
    except Exception:
        if turn_claim is not None:
            try:
                fail_conversation_turn(
                    db,
                    turn_claim,
                    failure_code=(
                        "execution_outcome_unknown"
                        if execution_started
                        else "safe_to_retry"
                    ),
                    recoverable=not execution_started,
                )
            except Exception as failure_error:
                logger.warning(
                    "Conversation turn failure state could not be saved (%s).",
                    type(failure_error).__name__,
                )
        raise

    return ConversationTurnResult(
        response=agent_result.response,
        session_id=active_session.id,
    )
