import uuid
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.base import UUIDTimestampMixin
from app.models.users import enum_col


class OrderType(StrEnum):
    IMMEDIATE = "immediate"
    SCHEDULED = "scheduled"
    PREORDER = "preorder"


class PaymentMethod(StrEnum):
    UPI = "upi"
    COD = "cod"


class PaymentStatus(StrEnum):
    UNSELECTED = "unselected"
    PENDING = "pending"
    PAID = "paid"
    COD_SELECTED = "cod_selected"
    FAILED = "failed"
    EXPIRED = "expired"


class OrderStatus(StrEnum):
    WAITING_ACCEPTANCE = "waiting_acceptance"
    PAYMENT_PENDING = "payment_pending"
    PAYMENT_CONFIRMED = "payment_confirmed"
    PREPARING = "preparing"
    READY_FOR_PICKUP = "ready_for_pickup"
    PARTNER_ASSIGNED = "partner_assigned"
    PICKED_UP = "picked_up"
    DELIVERED = "delivered"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    UNDELIVERABLE = "undeliverable"


class RefundStatus(StrEnum):
    INITIATED = "initiated"
    COMPLETED = "completed"
    FAILED = "failed"


class PlatformConfig(UUIDTimestampMixin, Base):
    """Admin-configurable operational rules (NFR-016, FR-095)."""

    __tablename__ = "platform_config"

    key: Mapped[str] = mapped_column(String(32), unique=True, default="default", nullable=False)
    commission_rate: Mapped[Decimal] = mapped_column(Numeric(5, 4), default=Decimal("0.1200"), nullable=False)
    kitchen_accept_seconds: Mapped[int] = mapped_column(Integer, default=120, nullable=False)
    upi_payment_seconds: Mapped[int] = mapped_column(Integer, default=300, nullable=False)
    max_cod_amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=Decimal("500.00"), nullable=False)
    cod_require_prepaid_first_order: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    cod_max_failed_before_suspend: Mapped[int] = mapped_column(Integer, default=2, nullable=False)
    delivery_offer_seconds: Mapped[int] = mapped_column(Integer, default=60, server_default="60", nullable=False)
    kitchen_incident_warn_limit: Mapped[int] = mapped_column(Integer, default=1, server_default="1", nullable=False)
    kitchen_incident_suspend_limit: Mapped[int] = mapped_column(Integer, default=3, server_default="3", nullable=False)
    delivery_base_payout: Mapped[Decimal] = mapped_column(
        Numeric(10, 2), default=Decimal("35.00"), server_default="35.00", nullable=False
    )
    delivery_per_km_payout: Mapped[Decimal] = mapped_column(
        Numeric(10, 2), default=Decimal("8.00"), server_default="8.00", nullable=False
    )
    cod_suspension_days: Mapped[int] = mapped_column(
        Integer, default=14, server_default="14", nullable=False
    )
    incident_window_days: Mapped[int] = mapped_column(
        Integer, default=30, server_default="30", nullable=False
    )
    subscription_auto_confirm: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true", nullable=False
    )
    max_delivery_offer_attempts: Mapped[int] = mapped_column(
        Integer, default=3, server_default="3", nullable=False
    )
    subscription_dispatch_lead_minutes: Mapped[int] = mapped_column(
        Integer, default=60, server_default="60", nullable=False
    )
    max_subscription_pause_days: Mapped[int] = mapped_column(
        Integer, default=30, server_default="30", nullable=False
    )


class Order(UUIDTimestampMixin, Base):
    __tablename__ = "orders"
    __table_args__ = (
        Index("ix_orders_kitchen_service_date", "kitchen_id", "service_date"),
    )

    order_code: Mapped[str] = mapped_column(String(24), unique=True, nullable=False, index=True)
    customer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    kitchen_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("kitchens.id", ondelete="RESTRICT"), nullable=False, index=True
    )

    order_type: Mapped[OrderType] = mapped_column(enum_col(OrderType), nullable=False)
    scheduled_slot: Mapped[str | None] = mapped_column(String(100), nullable=True)
    service_date: Mapped[date] = mapped_column(
        Date,
        server_default=text("(now() AT TIME ZONE 'Asia/Kolkata')::date"),
        nullable=False,
    )

    # Immutable snapshots at checkout (FR-020, FR-032, Section 5.2)
    delivery_address_snapshot: Mapped[dict] = mapped_column(JSONB, nullable=False)
    kitchen_name_snapshot: Mapped[str] = mapped_column(String(140), nullable=False)
    distance_km: Mapped[Decimal] = mapped_column(Numeric(6, 2), nullable=False)
    subtotal: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    delivery_fee: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    commission_rate_snapshot: Mapped[Decimal] = mapped_column(Numeric(5, 4), nullable=False)
    total_amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)

    status: Mapped[OrderStatus] = mapped_column(
        enum_col(OrderStatus), default=OrderStatus.WAITING_ACCEPTANCE, nullable=False, index=True
    )
    payment_method: Mapped[PaymentMethod | None] = mapped_column(enum_col(PaymentMethod), nullable=True)
    payment_status: Mapped[PaymentStatus] = mapped_column(
        enum_col(PaymentStatus), default=PaymentStatus.UNSELECTED, nullable=False
    )

    # Server-authoritative UTC deadlines (NFR-004)
    acceptance_deadline_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    payment_deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    prep_estimate_mins: Mapped[int] = mapped_column(Integer, default=20, nullable=False)
    delay_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    items: Mapped[list["OrderItem"]] = relationship(back_populates="order", cascade="all, delete-orphan")
    events: Mapped[list["OrderEvent"]] = relationship(
        back_populates="order", cascade="all, delete-orphan", order_by="OrderEvent.created_at"
    )


class OrderItem(Base):
    __tablename__ = "order_items"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    menu_item_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("menu_items.id", ondelete="SET NULL"), nullable=True
    )
    # Immutable item snapshots (FR-020)
    item_name: Mapped[str] = mapped_column(String(140), nullable=False)
    unit_price: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    is_veg: Mapped[bool] = mapped_column(Boolean, nullable=False)

    order: Mapped["Order"] = relationship(back_populates="items")


class OrderEvent(Base):
    __tablename__ = "order_events"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    status: Mapped[OrderStatus] = mapped_column(enum_col(OrderStatus), nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    actor_role: Mapped[str] = mapped_column(String(32), nullable=False)
    note: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    order: Mapped["Order"] = relationship(back_populates="events")


class Payment(UUIDTimestampMixin, Base):
    __tablename__ = "payments"
    __table_args__ = (
        CheckConstraint(
            "((order_id IS NOT NULL)::int + (subscription_id IS NOT NULL)::int + (fulfilment_id IS NOT NULL)::int) = 1",
            name="ck_payment_exactly_one_target",
        ),
    )

    order_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("orders.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    subscription_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("customer_subscriptions.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    fulfilment_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("subscription_fulfilments.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    method: Mapped[PaymentMethod] = mapped_column(enum_col(PaymentMethod), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    status: Mapped[PaymentStatus] = mapped_column(enum_col(PaymentStatus), nullable=False)
    provider_reference: Mapped[str | None] = mapped_column(String(120), unique=True, nullable=True, index=True)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Refund(UUIDTimestampMixin, Base):
    __tablename__ = "refunds"
    __table_args__ = (
        CheckConstraint(
            "((order_id IS NOT NULL)::int + (subscription_id IS NOT NULL)::int + (fulfilment_id IS NOT NULL)::int) = 1",
            name="ck_refund_exactly_one_target",
        ),
    )

    order_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("orders.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    subscription_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("customer_subscriptions.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    fulfilment_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("subscription_fulfilments.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    payment_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("payments.id", ondelete="SET NULL"), nullable=True
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    status: Mapped[RefundStatus] = mapped_column(
        enum_col(RefundStatus), default=RefundStatus.INITIATED, nullable=False
    )
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    provider_refund_ref: Mapped[str | None] = mapped_column(String(120), unique=True, nullable=True)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failure_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)