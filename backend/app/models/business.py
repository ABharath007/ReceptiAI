from sqlalchemy import Column, DateTime, Index, Integer, String
from sqlalchemy.sql import func

from app.database.base import Base

class Business(Base):
    __tablename__ = "businesses"

    id = Column(Integer, primary_key=True, index=True)
    slug = Column(String(120), nullable=False)
    public_slug = Column(String(120), nullable=True)
    name = Column(String(255), nullable=False)
    industry = Column(String(100), nullable=False)
    phone = Column(String(20), nullable=False)
    email = Column(String(255), nullable=False)
    address = Column(String(500))
    verification_status = Column(
    String(50),
    nullable=False,
    default="PENDING"
    )
    created_at = Column(
        DateTime(timezone=True),
        server_default=func.now()
    )
    updated_at = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now()
    )

    __table_args__ = (
        Index("uq_businesses_slug", "slug", unique=True),
        Index("uq_businesses_public_slug", "public_slug", unique=True),
    )
