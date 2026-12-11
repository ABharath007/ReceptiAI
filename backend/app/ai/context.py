from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Optional

from sqlalchemy.orm import Session

if TYPE_CHECKING:
    from app.services.conversation_turn_service import ConversationTurnClaim


@dataclass
class AgentContext:
    db: Session
    business_id: int
    channel: str = "web"

    customer_id: Optional[int] = None
    customer_phone: Optional[str] = None
    customer_verified: bool = False
    verified_phone_hash: Optional[str] = None

    session_id: Optional[int] = None
    customer_memory_summary: Optional[str] = None
    customer_memory_preferences: Optional[dict[str, Any]] = None
    turn_claim: Optional["ConversationTurnClaim"] = None
    operation_session_factory: Optional[Callable[[], Session]] = None
    operation_transaction_managed: bool = False
