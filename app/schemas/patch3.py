import uuid
from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.domain.geo import WEEKDAY_NAMES, validate_meal_slots
from app.models import (
    AccountStatus,
    DocumentVerificationStatus,
    FoodCategory,
    NotificationCategory,
    NotificationDeliveryStatus,
    UserRole,
)
from app.schemas.slice4 import TicketOut


class ORMBase(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# --- User Profile & Preferences (FR-006, FR-092) ---
class UserProfileUpdate(BaseModel):
    full_name: str | None = Field(default=None, min_length=2, max_length=120)
    email: str | None = None
    notifications_enabled: bool | None = None
    subscription_reminders: bool | None = None

    @model_validator(mode="after")
    def reject_null_required_fields(self):
        for fname in ("full_name", "notifications_enabled", "subscription_reminders"):
            if fname in self.model_fields_set and getattr(self, fname) is None:
                raise ValueError(f"'{fname}' cannot be null")
        return self


# --- Admin Config (NFR-016, FR-081, FR-095) ---
class PlatformConfigOut(ORMBase):
    commission_rate: Decimal
    kitchen_accept_seconds: int
    upi_payment_seconds: int
    max_cod_amount: Decimal
    cod_require_prepaid_first_order: bool
    cod_max_failed_before_suspend: int
    cod_suspension_days: int
    delivery_offer_seconds: int
    delivery_base_payout: Decimal
    delivery_per_km_payout: Decimal
    kitchen_incident_warn_limit: int
    kitchen_incident_suspend_limit: int
    incident_window_days: int
    subscription_auto_confirm: bool
    max_delivery_offer_attempts: int
    subscription_dispatch_lead_minutes: int
    max_subscription_pause_days: int


class PlatformConfigUpdate(BaseModel):
    commission_rate: Decimal | None = Field(default=None, ge=Decimal("0.0000"), le=Decimal("0.5000"))
    kitchen_accept_seconds: int | None = Field(default=None, ge=30, le=600)
    upi_payment_seconds: int | None = Field(default=None, ge=60, le=1800)
    max_cod_amount: Decimal | None = Field(default=None, ge=Decimal("0.00"), le=Decimal("50000.00"))
    cod_require_prepaid_first_order: bool | None = None
    cod_max_failed_before_suspend: int | None = Field(default=None, ge=1, le=20)
    cod_suspension_days: int | None = Field(default=None, ge=1, le=365)
    delivery_offer_seconds: int | None = Field(default=None, ge=15, le=300)
    delivery_base_payout: Decimal | None = Field(default=None, ge=Decimal("0.00"), le=Decimal("500.00"))
    delivery_per_km_payout: Decimal | None = Field(default=None, ge=Decimal("0.00"), le=Decimal("100.00"))
    kitchen_incident_warn_limit: int | None = Field(default=None, ge=1, le=10)
    kitchen_incident_suspend_limit: int | None = Field(default=None, ge=2, le=20)
    incident_window_days: int | None = Field(default=None, ge=1, le=365)
    subscription_auto_confirm: bool | None = None
    max_delivery_offer_attempts: int | None = Field(default=None, ge=1, le=10)
    subscription_dispatch_lead_minutes: int | None = Field(default=None, ge=15, le=240)
    max_subscription_pause_days: int | None = Field(default=None, ge=1, le=180)
    reason: str = Field(min_length=3, max_length=300)


class LocalityUpdate(BaseModel):
    service_radius_km: Decimal | None = Field(default=None, gt=0, le=50)
    base_delivery_fee: Decimal | None = Field(default=None, ge=0)
    per_km_delivery_fee: Decimal | None = Field(default=None, ge=0)
    is_active: bool | None = None
    reason: str = Field(min_length=3, max_length=300)


# --- Admin Account Provisioning, Moderation & FSSAI Compliance (FR-003, FR-083, NFR-018) ---
class AdminUserCreateRequest(BaseModel):
    role: UserRole
    full_name: str = Field(min_length=2, max_length=120)
    phone: str = Field(min_length=8, max_length=20)
    email: str | None = None
    password: str = Field(min_length=8, max_length=128)
    vehicle_type: str | None = None
    vehicle_number: str | None = None
    current_lat: Decimal | None = None
    current_lng: Decimal | None = None


class UserStatusUpdateRequest(BaseModel):
    status: AccountStatus
    reason: str = Field(min_length=3, max_length=500)


class DocumentReviewRequest(BaseModel):
    status: DocumentVerificationStatus
    reason: str = Field(min_length=3, max_length=500)


class KitchenFssaiUpdateRequest(BaseModel):
    fssai_number: str | None = Field(default=None, min_length=5, max_length=64)
    fssai_category: str | None = Field(default=None, min_length=3, max_length=64)
    fssai_valid_until: date
    reason: str = Field(min_length=3, max_length=500)


class KitchenComplianceItemOut(BaseModel):
    kitchen_id: uuid.UUID
    kitchen_name: str
    owner_name: str
    owner_phone: str
    is_active: bool
    fssai_number: str | None
    fssai_category: str | None
    fssai_valid_until: date | None
    compliance_issue: str


class AdminDashboardOut(BaseModel):
    orders_by_status: dict[str, int]
    pending_kitchen_applications: int
    active_kitchens: int
    online_delivery_partners: int
    open_support_tickets: int
    pending_refunds: int
    pending_ledger_payable: Decimal


# --- Kitchen Profile & Menu Editing (FR-014, FR-015) ---
class KitchenProfileUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=3, max_length=140)
    owner_bio: str | None = None
    cover_image_url: str | None = None
    cuisines: list[str] | None = Field(default=None, min_length=1)
    specialty: str | None = Field(default=None, max_length=160)
    operating_days: list[str] | None = Field(default=None, min_length=1)

    @field_validator("operating_days")
    @classmethod
    def check_operating_days(cls, v: list[str] | None) -> list[str] | None:
        if v is not None:
            invalid = [d for d in v if d not in WEEKDAY_NAMES]
            if invalid:
                raise ValueError(f"Invalid operating_days: {invalid}. Use Mon..Sun")
            return list(dict.fromkeys(v))
        return v

    @model_validator(mode="after")
    def reject_null_required_fields(self):
        for fname in ("name", "owner_bio", "cuisines", "specialty", "operating_days"):
            if fname in self.model_fields_set and getattr(self, fname) is None:
                raise ValueError(f"'{fname}' cannot be null")
        return self


class MenuItemUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=140)
    description: str | None = None
    image_url: str | None = None
    price: Decimal | None = Field(default=None, gt=0, max_digits=10, decimal_places=2)
    category: FoodCategory | None = None
    cuisine: str | None = None
    is_veg: bool | None = None
    is_available: bool | None = None
    prep_time_mins: int | None = Field(default=None, ge=5, le=180)
    portion_info: str | None = None
    allowed_order_types: list[str] | None = None
    meal_slots: list[str] | None = Field(default=None, min_length=1)

    @field_validator("meal_slots")
    @classmethod
    def check_meal_slots(cls, v: list[str] | None) -> list[str] | None:
        if v is not None:
            return validate_meal_slots(v)
        return v

    @model_validator(mode="after")
    def reject_null_required_fields(self):
        for fname in (
            "name",
            "description",
            "price",
            "category",
            "cuisine",
            "is_veg",
            "is_available",
            "prep_time_mins",
            "portion_info",
            "allowed_order_types",
            "meal_slots",
        ):
            if fname in self.model_fields_set and getattr(self, fname) is None:
                raise ValueError(f"'{fname}' cannot be null")
        return self


# --- Manual Ledger Adjustment (FR-087) ---
class LedgerAdjustmentRequest(BaseModel):
    kitchen_id: uuid.UUID
    amount: Decimal = Field(max_digits=10, decimal_places=2)
    description: str = Field(min_length=3, max_length=250)


# --- Support Ticket Notes & Search (FR-077, FR-078) ---
class TicketNoteCreate(BaseModel):
    body: str = Field(min_length=2, max_length=2000)
    is_internal: bool = False


class TicketNoteOut(ORMBase):
    id: uuid.UUID
    author_id: uuid.UUID
    author_role: str
    body: str
    is_internal: bool
    created_at: datetime


class TicketDetailOut(TicketOut):
    notes: list[TicketNoteOut]


class DeviceTokenCreate(BaseModel):
    platform: str = Field(pattern="^(android|ios|web)$")
    token: str = Field(min_length=8, max_length=255)


class DeviceTokenOut(ORMBase):
    id: uuid.UUID
    platform: str
    token: str
    is_active: bool
    created_at: datetime


class NotificationOut(ORMBase):
    id: uuid.UUID
    category: NotificationCategory
    is_transactional: bool
    title: str
    body: str
    entity_type: str | None
    entity_id: str | None
    push_eligible: bool
    delivery_status: NotificationDeliveryStatus
    provider_reference: str | None
    failure_reason: str | None
    push_delivered_at: datetime | None
    is_read: bool
    read_at: datetime | None
    created_at: datetime


class ForceCancelOrderRequest(BaseModel):
    reason: str = Field(min_length=4, max_length=500)
    issue_refund: bool = True


class DisputeRefundRequest(BaseModel):
    amount: Decimal | None = Field(default=None, gt=0, max_digits=10, decimal_places=2)
    reason: str = Field(min_length=5, max_length=500)
    debit_kitchen: bool = False