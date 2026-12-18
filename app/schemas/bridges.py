import uuid
from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict

from app.models import (
    DocumentType,
    DocumentVerificationStatus,
    KitchenApplicationStatus,
    OrderStatus,
    PaymentMethod,
    PaymentStatus,
)
from app.schemas.slice1 import ApplicationOut, MenuItemOut


class ORMBase(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# --- Kitchen Owner (/kitchen/me) ---
class KitchenOwnerProfileOut(ORMBase):
    id: uuid.UUID
    locality_id: uuid.UUID
    name: str
    owner_bio: str
    cuisines: list[str]
    specialty: str
    address: str
    area: str
    city: str
    application_status: KitchenApplicationStatus
    is_active: bool
    is_open: bool
    operating_days: list[str]
    operating_hours: str
    meal_slots: list[str]
    daily_capacity: int
    fssai_number: str | None
    fssai_category: str | None
    fssai_valid_until: date | None
    rating_avg: Decimal
    review_count: int


class VerificationDocOut(ORMBase):
    id: uuid.UUID
    doc_type: DocumentType
    file_key: str
    document_number: str | None
    metadata_category: str | None
    valid_until: date | None
    verification_status: DocumentVerificationStatus
    download_url: str | None = None


class VerificationDocSummaryOut(ORMBase):
    """FR-012: Redacted metadata for queue views; file_key/document_number require audited access."""

    id: uuid.UUID
    doc_type: DocumentType
    metadata_category: str | None
    valid_until: date | None
    verification_status: DocumentVerificationStatus


class KitchenMeOut(BaseModel):
    kitchen: KitchenOwnerProfileOut | None
    latest_application: ApplicationOut | None
    documents: list[VerificationDocOut]
    menu_items: list[MenuItemOut]


# --- Delivery Partner (/delivery/me & /delivery/active) ---
class DeliveryPartnerMeOut(BaseModel):
    user_id: uuid.UUID
    full_name: str
    phone: str
    vehicle_type: str
    vehicle_number: str
    is_online: bool
    current_lat: Decimal
    current_lng: Decimal
    rating_avg: Decimal
    completed_deliveries: int


class ActiveDeliveryOut(BaseModel):
    assignment_id: uuid.UUID
    order_id: uuid.UUID
    order_code: str
    status: OrderStatus
    kitchen_name: str
    kitchen_address: str
    kitchen_area: str
    customer_name: str
    customer_phone: str
    delivery_area: str
    delivery_address: str
    item_count: int
    payment_method: PaymentMethod | None
    payment_status: PaymentStatus
    cod_amount_to_collect: Decimal
    assigned_at: datetime
    picked_up_at: datetime | None


# --- Admin Queue & Audit Logs ---
class AdminKitchenApplicationItemOut(BaseModel):
    application_id: uuid.UUID
    kitchen_id: uuid.UUID
    kitchen_name: str
    owner_name: str
    owner_phone: str
    area: str
    city: str
    cuisines: list[str]
    fssai_number: str | None
    fssai_category: str | None
    status: KitchenApplicationStatus
    submitted_at: datetime | None
    review_note: str | None
    decided_at: datetime | None
    documents: list[VerificationDocSummaryOut]


class AuditLogOut(ORMBase):
    id: uuid.UUID
    actor_id: uuid.UUID | None
    actor_role: str
    action: str
    target_type: str
    target_id: str
    reason: str | None
    details: dict
    created_at: datetime