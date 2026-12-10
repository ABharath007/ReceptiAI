from dataclasses import dataclass
from typing import Any, Optional

from sqlalchemy.orm import Session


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
