import uuid
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.base import UUIDTimestampMixin
from app.models.orders import PaymentMethod, PaymentStatus
from app.models.users import enum_col


class SubscriptionPlanType(StrEnum):
    DAILY = "daily"
    MONTHLY = "monthly"


class SubscriptionPaymentOption(StrEnum):
    FULL_PLAN = "full_plan"
    PER_MEAL = "per_meal"


class SubscriptionStatus(StrEnum):
    PENDING_PAYMENT = "pending_payment"
    ACTIVE = "active"
    PAUSED = "paused"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


class FulfilmentStatus(StrEnum):
    SCHEDULED = "scheduled"
    PAUSED = "paused"
    SKIPPED = "skipped"
    DELIVERED = "delivered"
    CANCELLED = "cancelled"
    MISSED = "missed"


class TicketCategory(StrEnum):
    ORDER_PROBLEM = "order_problem"
    REPORT_KITCHEN = "report_kitchen"
    REPORT_REVIEW = "report_review"
    SUBSCRIPTION = "subscription"
    GENERAL = "general"


class TicketStatus(StrEnum):
    OPEN = "open"
    IN_REVIEW = "in_review"
    RESOLVED = "resolved"


class LedgerEntryType(StrEnum):
    ORDER_PAYOUT = "order_payout"
    CUSTOMER_MEAL_SUBSCRIPTION = "customer_meal_subscription"
    KITCHEN_PLATFORM_FEE = "kitchen_platform_fee"
    ADJUSTMENT = "adjustment"


class PayoutStatus(StrEnum):
    PENDING = "pending"
    SETTLED = "settled"
    DEDUCTED = "deducted"


class SubscriptionPlan(UUIDTimestampMixin, Base):
    __tablename__ = "subscription_plans"

    kitchen_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("kitchens.id", ondelete="CASCADE"), nullable=False, index=True
    )
    title: Mapped[str] = mapped_column(String(160), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="", nullable=False)
    plan_type: Mapped[SubscriptionPlanType] = mapped_column(enum_col(SubscriptionPlanType), nullable=False)
    slots: Mapped[list[str]] = mapped_column(ARRAY(String(24)), nullable=False)
    eligible_days: Mapped[list[str]] = mapped_column(
        ARRAY(String(16)), default=lambda: ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat"], nullable=False
    )
    duration_days: Mapped[int] = mapped_column(Integer, nullable=False)
    total_meals: Mapped[int] = mapped_column(Integer, nullable=False)
    price: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    per_meal_price: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    capacity: Mapped[int] = mapped_column(Integer, default=20, nullable=False)
    sample_menu: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_veg: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true", nullable=False)


class CustomerSubscription(UUIDTimestampMixin, Base):
    __tablename__ = "customer_subscriptions"

    customer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    kitchen_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("kitchens.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    plan_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("subscription_plans.id", ondelete="RESTRICT"), nullable=False
    )
    plan_title_snapshot: Mapped[str] = mapped_column(String(160), nullable=False)
    plan_type: Mapped[SubscriptionPlanType] = mapped_column(enum_col(SubscriptionPlanType), nullable=False)
    payment_option: Mapped[SubscriptionPaymentOption] = mapped_column(
        enum_col(SubscriptionPaymentOption), nullable=False
    )
    address_snapshot: Mapped[dict] = mapped_column(JSONB, nullable=False)
    price_snapshot: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    per_meal_price_snapshot: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[SubscriptionStatus] = mapped_column(
        enum_col(SubscriptionStatus), default=SubscriptionStatus.ACTIVE, nullable=False, index=True
    )
    payment_deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    paused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    fulfilments: Mapped[list["SubscriptionFulfilment"]] = relationship(
        back_populates="subscription",
        cascade="all, delete-orphan",
        order_by="SubscriptionFulfilment.scheduled_date",
    )
    is_veg_snapshot: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true", nullable=False)


class SubscriptionFulfilment(UUIDTimestampMixin, Base):
    """FR-055 & BR-020: Distinct fulfilment record for each scheduled subscription meal."""

    __tablename__ = "subscription_fulfilments"

    subscription_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("customer_subscriptions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    kitchen_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("kitchens.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    scheduled_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    meal_slot: Mapped[str] = mapped_column(String(24), nullable=False)
    status: Mapped[FulfilmentStatus] = mapped_column(
        enum_col(FulfilmentStatus), default=FulfilmentStatus.SCHEDULED, nullable=False
    )
    payment_method: Mapped[PaymentMethod | None] = mapped_column(enum_col(PaymentMethod), nullable=True)
    payment_status: Mapped[PaymentStatus] = mapped_column(
        enum_col(PaymentStatus),
        default=PaymentStatus.UNSELECTED,
        server_default="unselected",
        nullable=False,
    )
    payment_deadline_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    order_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("orders.id", ondelete="SET NULL"),
        unique=True,
        nullable=True,
        index=True,
    )

    subscription: Mapped["CustomerSubscription"] = relationship(back_populates="fulfilments")


class Review(UUIDTimestampMixin, Base):
    """FR-073 to FR-075: Completed-order-only reviews; intentionally no public kitchen-owner reply column."""

    __tablename__ = "reviews"

    order_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("orders.id", ondelete="RESTRICT"), unique=True, nullable=False
    )
    customer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    kitchen_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("kitchens.id", ondelete="CASCADE"), nullable=False, index=True
    )
    rating: Mapped[int] = mapped_column(Integer, nullable=False)
    comment: Mapped[str] = mapped_column(Text, nullable=False)
    photo_url: Mapped[str | None] = mapped_column(Text, nullable=True)


class SupportTicketNote(UUIDTimestampMixin, Base):
    """FR-077 & FR-078: Public conversation thread and internal staff notes."""

    __tablename__ = "support_ticket_notes"

    ticket_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("support_tickets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    author_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    author_role: Mapped[str] = mapped_column(String(32), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    is_internal: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    ticket: Mapped["SupportTicket"] = relationship(back_populates="notes")


class SupportTicket(UUIDTimestampMixin, Base):
    __tablename__ = "support_tickets"

    ticket_code: Mapped[str] = mapped_column(String(24), unique=True, nullable=False, index=True)
    requester_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    category: Mapped[TicketCategory] = mapped_column(enum_col(TicketCategory), nullable=False)
    order_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("orders.id", ondelete="SET NULL"), nullable=True
    )
    kitchen_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("kitchens.id", ondelete="SET NULL"), nullable=True
    )
    review_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("reviews.id", ondelete="SET NULL"), nullable=True
    )
    subject: Mapped[str] = mapped_column(String(160), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[TicketStatus] = mapped_column(
        enum_col(TicketStatus), default=TicketStatus.OPEN, nullable=False, index=True
    )
    assigned_staff_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    resolution_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    notes: Mapped[list["SupportTicketNote"]] = relationship(
        back_populates="ticket",
        cascade="all, delete-orphan",
        order_by="SupportTicketNote.created_at",
    )


class KitchenPayout(UUIDTimestampMixin, Base):
    """FR-088: Auditable settlement record with provider reference."""

    __tablename__ = "kitchen_payouts"

    kitchen_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("kitchens.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    provider_reference: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)
    settled_by_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    settled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class KitchenLedgerEntry(UUIDTimestampMixin, Base):
    """FR-085 to FR-089 & BR-021: Reconciled earnings separating customer meal plans from owner platform fees."""

    __tablename__ = "kitchen_ledger_entries"

    kitchen_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("kitchens.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    order_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("orders.id", ondelete="SET NULL"), nullable=True
    )
    subscription_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("customer_subscriptions.id", ondelete="SET NULL"), nullable=True
    )
    payout_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("kitchen_payouts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    entry_type: Mapped[LedgerEntryType] = mapped_column(enum_col(LedgerEntryType), nullable=False, index=True)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    gross_amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    commission_amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)
    adjustment_amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)
    net_amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    payout_status: Mapped[PayoutStatus] = mapped_column(
        enum_col(PayoutStatus), default=PayoutStatus.PENDING, nullable=False, index=True
    )
    idempotency_key: Mapped[str | None] = mapped_column(String(120), unique=True, nullable=True, index=True)