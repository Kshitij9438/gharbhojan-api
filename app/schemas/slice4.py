import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.geo import validate_meal_slots
from app.models.operations import (
    FulfilmentStatus,
    LedgerEntryType,
    PayoutStatus,
    SubscriptionPaymentOption,
    SubscriptionPlanType,
    SubscriptionStatus,
    TicketCategory,
    TicketStatus,
)
from app.models.orders import PaymentMethod, PaymentStatus

VALID_WEEKDAYS = {"Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"}


class ORMBase(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# --- Subscriptions ---
class SubscriptionPlanCreate(BaseModel):
    title: str = Field(min_length=3, max_length=160)
    description: str = ""
    plan_type: SubscriptionPlanType
    slots: list[str] = Field(min_length=1)
    eligible_days: list[str] = Field(default_factory=lambda: ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat"])
    duration_days: int = Field(ge=1, le=31)
    price: Decimal = Field(gt=0, max_digits=10, decimal_places=2)
    per_meal_price: Decimal = Field(gt=0, max_digits=10, decimal_places=2)
    capacity: int = Field(default=20, ge=1, le=200)
    sample_menu: list[str] = Field(default_factory=list)
    is_veg: bool = True

    @model_validator(mode="after")
    def enforce_daily_or_monthly_only(self):
        # FR-051 & BR-019: Daily (1 day) or Monthly (20-31 days) only in MVP
        if self.plan_type == SubscriptionPlanType.DAILY and self.duration_days != 1:
            raise ValueError("Daily plans must have duration_days = 1")
        if self.plan_type == SubscriptionPlanType.MONTHLY and not (20 <= self.duration_days <= 31):
            raise ValueError("Monthly plans must have duration_days between 20 and 31")
        if not self.eligible_days:
            raise ValueError("eligible_days must contain at least one weekday")
        invalid_days = [d for d in self.eligible_days if d not in VALID_WEEKDAYS]
        if invalid_days:
            raise ValueError(f"Invalid eligible_days: {invalid_days}. Use Mon..Sun")
        self.eligible_days = list(dict.fromkeys(self.eligible_days))
        self.slots = validate_meal_slots(self.slots)
        return self


class SubscriptionPlanOut(ORMBase):
    id: uuid.UUID
    kitchen_id: uuid.UUID
    title: str
    description: str
    plan_type: SubscriptionPlanType
    slots: list[str]
    eligible_days: list[str]
    duration_days: int
    total_meals: int
    price: Decimal
    per_meal_price: Decimal
    capacity: int
    sample_menu: list[str]
    is_active: bool
    is_veg: bool = True

class SubscriptionPlanUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=3, max_length=160)
    description: str | None = None
    slots: list[str] | None = Field(default=None, min_length=1)
    eligible_days: list[str] | None = Field(default=None, min_length=1)
    price: Decimal | None = Field(default=None, gt=0, max_digits=10, decimal_places=2)
    per_meal_price: Decimal | None = Field(default=None, gt=0, max_digits=10, decimal_places=2)
    capacity: int | None = Field(default=None, ge=1, le=200)
    sample_menu: list[str] | None = None
    is_active: bool | None = None
    is_veg: bool | None = None

    @model_validator(mode="after")
    def validate_updates(self):
        non_nullable = (
            "title",
            "description",
            "slots",
            "eligible_days",
            "price",
            "per_meal_price",
            "capacity",
            "sample_menu",
            "is_active",
            "is_veg",
        )
        for fname in non_nullable:
            if fname in self.model_fields_set and getattr(self, fname) is None:
                raise ValueError(f"'{fname}' cannot be null")
        if self.eligible_days is not None:
            invalid_days = [d for d in self.eligible_days if d not in VALID_WEEKDAYS]
            if invalid_days:
                raise ValueError(f"Invalid eligible_days: {invalid_days}. Use Mon..Sun")
            self.eligible_days = list(dict.fromkeys(self.eligible_days))
        if self.slots is not None:
            self.slots = validate_meal_slots(self.slots)
        return self
class SubscribeRequest(BaseModel):
    plan_id: uuid.UUID
    address_id: uuid.UUID
    payment_option: SubscriptionPaymentOption
    start_date: date | None = None


class FulfilmentOut(ORMBase):
    id: uuid.UUID
    scheduled_date: date
    meal_slot: str
    status: FulfilmentStatus
    payment_method: PaymentMethod | None = None
    payment_status: PaymentStatus = PaymentStatus.UNSELECTED
    order_id: uuid.UUID | None = None
    payment_deadline_at: datetime | None = None


class CustomerSubscriptionOut(ORMBase):
    id: uuid.UUID
    kitchen_id: uuid.UUID
    plan_id: uuid.UUID
    plan_title_snapshot: str
    plan_type: SubscriptionPlanType
    payment_option: SubscriptionPaymentOption
    price_snapshot: Decimal
    per_meal_price_snapshot: Decimal
    start_date: date
    status: SubscriptionStatus
    payment_deadline_at: datetime | None = None
    paused_at: datetime | None = None
    remaining_meals: int
    served_meals: int
    skipped_meals: int
    payment_reference: str | None = None
    checkout_payload: dict[str, Any] | None = None
    refund_initiated: bool = False
    fulfilments: list[FulfilmentOut]
    missed_meals: int = 0
    is_veg_snapshot: bool = True


# --- Reviews ---
class ReviewCreateRequest(BaseModel):
    order_id: uuid.UUID
    rating: int = Field(ge=1, le=5)
    comment: str = Field(min_length=3, max_length=1000)
    photo_url: str | None = None


class ReviewOut(ORMBase):
    id: uuid.UUID
    order_id: uuid.UUID
    kitchen_id: uuid.UUID
    rating: int
    comment: str
    photo_url: str | None
    created_at: datetime


# --- Support Tickets ---
class TicketCreateRequest(BaseModel):
    category: TicketCategory
    subject: str = Field(min_length=3, max_length=160)
    description: str = Field(min_length=5, max_length=2000)
    order_id: uuid.UUID | None = None
    kitchen_id: uuid.UUID | None = None
    review_id: uuid.UUID | None = None


class TicketResolveRequest(BaseModel):
    status: TicketStatus
    resolution_note: str = Field(min_length=5, max_length=2000)


class TicketOut(ORMBase):
    id: uuid.UUID
    ticket_code: str
    requester_id: uuid.UUID
    category: TicketCategory
    order_id: uuid.UUID | None
    kitchen_id: uuid.UUID | None
    review_id: uuid.UUID | None
    subject: str
    description: str
    status: TicketStatus
    resolution_note: str | None
    resolved_at: datetime | None
    created_at: datetime


# --- Kitchen Earnings Ledger & Payouts ---
class PlatformFeeChargeRequest(BaseModel):
    kitchen_id: uuid.UUID
    amount: Decimal = Field(gt=0, max_digits=10, decimal_places=2)
    description: str = Field(min_length=3, max_length=250)


class SettlePayoutRequest(BaseModel):
    kitchen_id: uuid.UUID
    provider_reference: str = Field(min_length=4, max_length=120)


class LedgerEntryOut(ORMBase):
    id: uuid.UUID
    order_id: uuid.UUID | None
    subscription_id: uuid.UUID | None
    entry_type: LedgerEntryType
    description: str
    gross_amount: Decimal
    commission_amount: Decimal
    adjustment_amount: Decimal
    net_amount: Decimal
    payout_status: PayoutStatus
    created_at: datetime


class KitchenEarningsSummaryOut(BaseModel):
    kitchen_id: uuid.UUID
    order_gross_sales: Decimal
    customer_meal_plan_gross: Decimal
    total_commission: Decimal
    total_adjustments: Decimal
    kitchen_platform_fees: Decimal
    pending_payable_balance: Decimal
    settled_payout_total: Decimal
    entries: list[LedgerEntryOut]
    completed_order_count: int = 0
    total_refund_reversals: Decimal = Decimal("0.00")


class FulfilmentPaymentRequest(BaseModel):
    method: PaymentMethod


class FulfilmentPaymentResponse(BaseModel):
    fulfilment: FulfilmentOut
    provider_reference: str | None = None
    checkout_payload: dict[str, Any] | None = None


class KitchenFulfilmentItemOut(BaseModel):
    """INT-004: Kitchen view of scheduled subscription meals (delivery address redacted to area)."""

    fulfilment_id: uuid.UUID
    subscription_id: uuid.UUID
    plan_title: str
    customer_name: str
    delivery_area: str
    scheduled_date: date
    meal_slot: str
    status: FulfilmentStatus
    payment_option: SubscriptionPaymentOption
    payment_method: PaymentMethod | None
    payment_status: PaymentStatus
    order_id: uuid.UUID | None
    can_dispatch: bool