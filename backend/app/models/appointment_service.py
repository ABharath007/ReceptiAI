from sqlalchemy import (
    Column,
    Integer,
    ForeignKey,
    UniqueConstraint,
)

from app.database.base import Base


class AppointmentService(Base):
    __tablename__ = "appointment_services"

    __table_args__ = (
        UniqueConstraint(
            "appointment_id",
            "service_id",
            name="uq_appointment_services_appointment_service",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)

    appointment_id = Column(
        Integer,
        ForeignKey("appointments.id"),
        nullable=False
    )

    service_id = Column(
        Integer,
        ForeignKey("services.id"),
        nullable=False
    )