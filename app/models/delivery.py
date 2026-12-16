from datetime import datetime
from decimal import Decimal
from enum import StrEnum
import uuid

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, Numeric, String, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.base import UUIDTimestampMixin
from app.models.users import enum_col
from sqlalchemy import Index, text 

class DeliveryOfferStatus(StrEnum):
    PENDING = "pending"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    EXPIRED = "expired"


class FaultAttribution(StrEnum):
    CUSTOMER = "customer"
    KITCHEN = "kitchen"
    DELIVERY_PARTNER = "delivery_partner"
    PLATFORM = "platform"


class KitchenIncidentType(StrEnum):
    ACCEPTANCE_TIMEOUT = "acceptance_timeout"
    POST_ACCEPTANCE_CANCEL = "post_acceptance_cancel"


class KitchenPenaltyAction(StrEnum):
    WARNING = "warning"
    REDUCED_VISIBILITY = "reduced_visibility"
    SUSPENDED = "suspended"


class DeliveryPartnerProfile(UUIDTimestampMixin, Base):
    __tablename__ = "delivery_partner_profiles"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    vehicle_type: Mapped[str] = mapped_column(String(60), nullable=False)
    vehicle_number: Mapped[str] = mapped_column(String(32), nullable=False)
    is_online: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    current_lat: Mapped[Decimal] = mapped_column(Numeric(9, 6), nullable=False)
    current_lng: Mapped[Decimal] = mapped_column(Numeric(9, 6), nullable=False)
    rating_avg: Mapped[Decimal] = mapped_column(Numeric(3, 2), default=Decimal("4.80"), nullable=False)
    completed_deliveries: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class DeliveryOffer(UUIDTimestampMixin, Base):
    __tablename__ = "delivery_offers"

    order_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    partner_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    attempt_number: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    distance_to_kitchen_km: Mapped[Decimal] = mapped_column(Numeric(6, 2), nullable=False)
    payout_amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    status: Mapped[DeliveryOfferStatus] = mapped_column(
        enum_col(DeliveryOfferStatus), default=DeliveryOfferStatus.PENDING, nullable=False, index=True
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    responded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class DeliveryAssignment(UUIDTimestampMixin, Base):
    __tablename__ = "delivery_assignments"
    __table_args__ = (
     Index(
         "uq_delivery_assignments_active_order",
         "order_id",
         unique=True,
         postgresql_where=text("failed_at IS NULL"),
     ),
     Index(
         "uq_delivery_assignments_active_partner",
         "partner_id",
         unique=True,
         postgresql_where=text("delivered_at IS NULL AND failed_at IS NULL"),
     ),
 )

    order_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("orders.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    partner_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    assigned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    picked_up_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    cod_collected: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class UndeliverableResolution(UUIDTimestampMixin, Base):
    """FR-096 & BR-028: Mandatory fault attribution & refund outcome for undeliverable orders."""

    __tablename__ = "undeliverable_resolutions"

    order_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("orders.id", ondelete="RESTRICT"), unique=True, nullable=False
    )
    fault_attribution: Mapped[FaultAttribution] = mapped_column(enum_col(FaultAttribution), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    resolved_by_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    refund_issued: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class KitchenIncident(UUIDTimestampMixin, Base):
    """FR-097 & BR-029: Kitchen reliability tracking & graduated penalties."""

    __tablename__ = "kitchen_incidents"

    kitchen_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("kitchens.id", ondelete="CASCADE"), nullable=False, index=True
    )
    order_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("orders.id", ondelete="CASCADE"), nullable=False
    )
    incident_type: Mapped[KitchenIncidentType] = mapped_column(enum_col(KitchenIncidentType), nullable=False)
    action_taken: Mapped[KitchenPenaltyAction] = mapped_column(enum_col(KitchenPenaltyAction), nullable=False)
    note: Mapped[str] = mapped_column(Text, nullable=False)