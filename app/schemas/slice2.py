import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.models.orders import OrderStatus, OrderType, PaymentMethod, PaymentStatus, RefundStatus


class ORMBase(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class OrderItemInput(BaseModel):
    menu_item_id: uuid.UUID
    quantity: int = Field(ge=1, le=20)
    # Intentionally NO customization / cooking_instructions field (FR-031, BR-005)


class OrderCreateRequest(BaseModel):
    kitchen_id: uuid.UUID
    address_id: uuid.UUID
    order_type: OrderType = OrderType.IMMEDIATE
    scheduled_slot: str | None = Field(default=None, max_length=100)
    items: list[OrderItemInput] = Field(min_length=1)
    scheduled_date: date | None = None


class PaymentSelectRequest(BaseModel):
    method: PaymentMethod


class KitchenRejectOrCancelRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=300)


class KitchenDelayRequest(BaseModel):
    revised_prep_mins: int = Field(ge=5, le=180)
    delay_note: str = Field(min_length=3, max_length=300)


class UpiWebhookPayload(BaseModel):
    provider_reference: str = Field(min_length=4, max_length=120)
    status: str = Field(pattern="^(succeeded|failed)$")
    amount: Decimal = Field(gt=0, max_digits=10, decimal_places=2)


class OrderItemOut(ORMBase):
    id: uuid.UUID
    item_name: str
    unit_price: Decimal
    quantity: int
    is_veg: bool


class OrderQuoteItemOut(BaseModel):
    menu_item_id: uuid.UUID
    item_name: str
    unit_price: Decimal
    quantity: int
    line_total: Decimal
    is_veg: bool


class OrderQuoteOut(BaseModel):
    kitchen_id: uuid.UUID
    kitchen_name: str
    order_type: OrderType
    service_date: date
    scheduled_slot: str | None
    distance_km: Decimal
    subtotal: Decimal
    delivery_fee: Decimal
    total_amount: Decimal
    estimated_prep_mins: int
    estimated_travel_mins: int | None = None
    routing_provider: str | None = None
    cod_eligible: bool
    cod_ineligible_reason: str | None = None
    items: list[OrderQuoteItemOut]


class OrderEventOut(ORMBase):
    status: OrderStatus
    actor_role: str
    note: str
    created_at: datetime


class OrderOut(ORMBase):
    id: uuid.UUID
    order_code: str
    customer_id: uuid.UUID
    kitchen_id: uuid.UUID
    kitchen_name_snapshot: str
    order_type: OrderType
    scheduled_slot: str | None
    service_date: date
    delivery_address_snapshot: dict
    distance_km: Decimal
    subtotal: Decimal
    delivery_fee: Decimal
    total_amount: Decimal
    status: OrderStatus
    payment_method: PaymentMethod | None
    payment_status: PaymentStatus
    acceptance_deadline_at: datetime
    accepted_at: datetime | None
    payment_deadline_at: datetime | None
    prep_estimate_mins: int
    delay_note: str | None
    failure_reason: str | None
    items: list[OrderItemOut]
    events: list[OrderEventOut]
    created_at: datetime


class PaymentSelectResponse(BaseModel):
    order: OrderOut
    provider_reference: str | None = None
    checkout_payload: dict[str, Any] | None = None


class RefundOut(ORMBase):
    id: uuid.UUID
    order_id: uuid.UUID | None
    subscription_id: uuid.UUID | None
    payment_id: uuid.UUID | None
    amount: Decimal
    status: RefundStatus
    reason: str
    provider_refund_ref: str | None
    processed_at: datetime | None
    created_at: datetime
    fulfilment_id: uuid.UUID | None = None