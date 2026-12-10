from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    JSON,
    Text,
    UniqueConstraint,
)
from sqlalchemy.sql import func, text

from app.database.base import Base


class CustomerMemory(Base):
    __tablename__ = "customer_memories"

    id = Column(Integer, primary_key=True)
    business_id = Column(
        Integer,
        ForeignKey(
            "businesses.id",
            name="fk_customer_memories_business",
        ),
        nullable=False,
    )
    customer_id = Column(
        Integer,
        ForeignKey(
            "customers.id",
            name="fk_customer_memories_customer",
        ),
        nullable=False,
    )
    summary = Column(Text, nullable=True)
    preferences = Column(
        JSON,
        nullable=False,
        default=dict,
        server_default=text("'{}'"),
    )
    through_sequence_no = Column(Integer, nullable=False, default=0, server_default="0")
    version = Column(Integer, nullable=False, default=1, server_default="1")
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["business_id", "customer_id"],
            ["customers.business_id", "customers.id"],
            name="fk_customer_memories_business_customer",
        ),
        UniqueConstraint(
            "business_id",
            "customer_id",
            name="uq_customer_memories_business_customer",
        ),
        CheckConstraint(
            "through_sequence_no >= 0",
            name="ck_customer_memories_sequence_nonnegative",
        ),
        CheckConstraint(
            "version > 0",
            name="ck_customer_memories_version_positive",
        ),
        Index(
            "ix_customer_memories_business_updated",
            "business_id",
            "updated_at",
        ),
    )
