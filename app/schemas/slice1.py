import uuid
from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.domain.geo import WEEKDAY_NAMES, validate_meal_slots, validate_operating_hours
from app.models import AccountStatus, DocumentType, FoodCategory, KitchenApplicationStatus, OtpPurpose, UserRole


class ORMBase(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# --- Auth & Users ---
class RegisterRequest(BaseModel):
    full_name: str = Field(min_length=2, max_length=120)
    phone: str = Field(min_length=8, max_length=20)
    email: str | None = None
    password: str = Field(min_length=8, max_length=128)
    role: UserRole = UserRole.CUSTOMER


class LoginRequest(BaseModel):
    phone: str
    password: str


class OtpRequest(BaseModel):
    phone: str = Field(min_length=8, max_length=20)
    purpose: OtpPurpose = OtpPurpose.LOGIN


class OtpRequestResponse(BaseModel):
    phone: str
    purpose: OtpPurpose
    expires_in: int
    cooldown_seconds: int
    provider: str


class OtpVerifyRequest(BaseModel):
    phone: str = Field(min_length=8, max_length=20)
    otp: str = Field(pattern=r"^\d{6}$")
    purpose: OtpPurpose = OtpPurpose.LOGIN
    full_name: str | None = Field(default=None, min_length=2, max_length=120)
    email: str | None = None
    role: UserRole = UserRole.CUSTOMER


class RefreshTokenRequest(BaseModel):
    refresh_token: str = Field(min_length=16, max_length=256)


class LogoutRequest(BaseModel):
    refresh_token: str = Field(min_length=16, max_length=256)


class UserOut(ORMBase):
    id: uuid.UUID
    role: UserRole
    status: AccountStatus = AccountStatus.ACTIVE
    full_name: str
    phone: str
    phone_verified_at: datetime | None = None
    email: str | None
    notifications_enabled: bool = True
    subscription_reminders: bool = True


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str | None = None
    token_type: str = "bearer"  # noqa: S105
    user: UserOut


class AddressCreate(BaseModel):
    label: str = Field(min_length=1, max_length=50)
    line1: str = Field(min_length=4)
    landmark: str | None = None
    area: str = Field(min_length=2, max_length=100)
    city: str = Field(min_length=2, max_length=100)
    pincode: str = Field(min_length=4, max_length=12)
    latitude: Decimal | None = None
    longitude: Decimal | None = None
    is_default: bool = False


class AddressOut(ORMBase):
    id: uuid.UUID
    label: str
    line1: str
    landmark: str | None
    area: str
    city: str
    pincode: str
    latitude: Decimal | None
    longitude: Decimal | None
    is_default: bool


class AddressUpdate(BaseModel):
    label: str | None = Field(default=None, min_length=1, max_length=50)
    line1: str | None = Field(default=None, min_length=4)
    landmark: str | None = None
    area: str | None = Field(default=None, min_length=2, max_length=100)
    city: str | None = Field(default=None, min_length=2, max_length=100)
    pincode: str | None = Field(default=None, min_length=4, max_length=12)
    latitude: Decimal | None = None
    longitude: Decimal | None = None
    is_default: bool | None = None

    @model_validator(mode="after")
    def reject_null_required_fields(self):
        for fname in ("label", "line1", "area", "city", "pincode", "is_default"):
            if fname in self.model_fields_set and getattr(self, fname) is None:
                raise ValueError(f"'{fname}' cannot be null")
        return self


# --- Localities (Admin) ---
class LocalityCreate(BaseModel):
    city: str
    name: str
    center_lat: Decimal
    center_lng: Decimal
    service_radius_km: Decimal = Decimal("4.00")
    base_delivery_fee: Decimal = Decimal("25.00")
    per_km_delivery_fee: Decimal = Decimal("8.00")


class LocalityOut(ORMBase):
    id: uuid.UUID
    city: str
    name: str
    service_radius_km: Decimal
    base_delivery_fee: Decimal
    per_km_delivery_fee: Decimal
    is_active: bool


# --- Kitchen Onboarding, Profile & Menus ---
class KitchenCreateRequest(BaseModel):
    locality_id: uuid.UUID
    name: str = Field(min_length=3, max_length=140)
    owner_bio: str = ""
    cuisines: list[str] = Field(min_length=1)
    specialty: str = ""
    address: str = Field(min_length=5)
    area: str
    city: str
    latitude: Decimal
    longitude: Decimal
    fssai_number: str = Field(min_length=5, max_length=64)
    fssai_category: str = Field(min_length=3, max_length=64)


class DocumentUploadRequest(BaseModel):
    doc_type: DocumentType
    file_key: str = Field(min_length=3)
    document_number: str | None = None
    metadata_category: str | None = None
    valid_until: date | None = None

    @model_validator(mode="after")
    def require_fssai_expiry(self):
        if self.doc_type == DocumentType.FSSAI_LICENCE and self.valid_until is None:
            raise ValueError("valid_until is required for fssai_licence documents")
        return self


class ApplicationDecisionRequest(BaseModel):
    status: KitchenApplicationStatus
    reason: str = Field(min_length=3, max_length=500)


class KitchenOpsUpdate(BaseModel):
    is_open: bool | None = None
    operating_hours: str | None = None
    meal_slots: list[str] | None = Field(default=None, min_length=1)
    daily_capacity: int | None = Field(default=None, ge=1, le=500)
    operating_days: list[str] | None = Field(default=None, min_length=1)

    @field_validator("operating_hours")
    @classmethod
    def check_operating_hours(cls, v: str | None) -> str | None:
        if v is not None:
            return validate_operating_hours(v)
        return v

    @field_validator("operating_days")
    @classmethod
    def check_operating_days(cls, v: list[str] | None) -> list[str] | None:
        if v is not None:
            invalid = [d for d in v if d not in WEEKDAY_NAMES]
            if invalid:
                raise ValueError(f"Invalid operating_days: {invalid}. Use Mon..Sun")
            return list(dict.fromkeys(v))
        return v

    @field_validator("meal_slots")
    @classmethod
    def check_meal_slots(cls, v: list[str] | None) -> list[str] | None:
        if v is not None:
            return validate_meal_slots(v)
        return v


class MenuItemCreate(BaseModel):
    name: str = Field(min_length=2, max_length=140)
    description: str = ""
    image_url: str | None = None
    price: Decimal = Field(gt=0, max_digits=10, decimal_places=2)
    category: FoodCategory
    cuisine: str
    is_veg: bool = True
    prep_time_mins: int = Field(default=20, ge=5, le=180)
    portion_info: str = "Serves 1"
    allowed_order_types: list[str] = Field(default_factory=lambda: ["immediate", "scheduled", "preorder"])
    meal_slots: list[str] = Field(default_factory=lambda: ["Lunch", "Dinner"], min_length=1)

    @field_validator("meal_slots")
    @classmethod
    def check_meal_slots(cls, v: list[str]) -> list[str]:
        return validate_meal_slots(v)


class MenuItemOut(ORMBase):
    id: uuid.UUID
    kitchen_id: uuid.UUID
    name: str
    description: str
    image_url: str | None
    price: Decimal
    category: FoodCategory
    cuisine: str
    is_veg: bool
    is_available: bool
    prep_time_mins: int
    portion_info: str
    allowed_order_types: list[str]
    meal_slots: list[str]


class KitchenPublicOut(ORMBase):
    id: uuid.UUID
    name: str
    owner_bio: str
    cuisines: list[str]
    specialty: str
    area: str
    city: str
    is_open: bool
    operating_hours: str
    meal_slots: list[str]
    fssai_number: str | None
    fssai_category: str | None
    rating_avg: Decimal
    review_count: int
    distance_km: Decimal | None = None
    estimated_delivery_fee: Decimal | None = None
    estimated_prep_mins: int | None = None


class ApplicationOut(ORMBase):
    id: uuid.UUID
    kitchen_id: uuid.UUID
    status: KitchenApplicationStatus
    submitted_at: datetime | None
    review_note: str | None
    decided_at: datetime | None