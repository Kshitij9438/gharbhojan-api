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
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import ARRAY, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.base import UUIDTimestampMixin
from app.models.users import enum_col


class KitchenApplicationStatus(StrEnum):
    DRAFT = "draft"
    SUBMITTED = "submitted"
    UNDER_REVIEW = "under_review"
    CORRECTION_REQUIRED = "correction_required"
    APPROVED = "approved"
    REJECTED = "rejected"


class DocumentType(StrEnum):
    IDENTITY_PROOF = "identity_proof"
    ADDRESS_PROOF = "address_proof"
    FSSAI_LICENCE = "fssai_licence"
    KITCHEN_PHOTO = "kitchen_photo"


class DocumentVerificationStatus(StrEnum):
    PENDING = "pending"
    VERIFIED = "verified"
    REJECTED = "rejected"


class FoodCategory(StrEnum):
    BREAKFAST = "Breakfast"
    LUNCH = "Lunch"
    DINNER = "Dinner"
    SNACKS = "Snacks"
    BEVERAGES = "Beverages"


class Locality(UUIDTimestampMixin, Base):
    __tablename__ = "localities"
    __table_args__ = (UniqueConstraint("city", "name", name="uq_locality_city_name"),)

    city: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    center_lat: Mapped[Decimal] = mapped_column(Numeric(9, 6), nullable=False)
    center_lng: Mapped[Decimal] = mapped_column(Numeric(9, 6), nullable=False)
    service_radius_km: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=Decimal("4.00"), nullable=False)
    base_delivery_fee: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=Decimal("25.00"), nullable=False)
    per_km_delivery_fee: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=Decimal("8.00"), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class Kitchen(UUIDTimestampMixin, Base):
    __tablename__ = "kitchens"

    # BR-001: One kitchen per kitchen-owner account in MVP
    owner_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), unique=True, nullable=False
    )
    locality_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("localities.id", ondelete="RESTRICT"), nullable=False, index=True
    )

    name: Mapped[str] = mapped_column(String(140), nullable=False)
    owner_bio: Mapped[str] = mapped_column(Text, default="", nullable=False)
    cover_image_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    cuisines: Mapped[list[str]] = mapped_column(ARRAY(String(64)), default=list, nullable=False)
    specialty: Mapped[str] = mapped_column(String(160), default="", nullable=False)

    address: Mapped[str] = mapped_column(Text, nullable=False)
    area: Mapped[str] = mapped_column(String(100), nullable=False)
    city: Mapped[str] = mapped_column(String(100), nullable=False)
    latitude: Mapped[Decimal] = mapped_column(Numeric(9, 6), nullable=False)
    longitude: Mapped[Decimal] = mapped_column(Numeric(9, 6), nullable=False)

    # Approval, admin suspension, and owner availability controls
    application_status: Mapped[KitchenApplicationStatus] = mapped_column(
        enum_col(KitchenApplicationStatus),
        default=KitchenApplicationStatus.DRAFT,
        nullable=False,
        index=True,
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    is_open: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    operating_days: Mapped[list[str]] = mapped_column(
        ARRAY(String(16)), default=lambda: ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat"], nullable=False
    )
    operating_hours: Mapped[str] = mapped_column(String(80), default="08:00 AM - 09:30 PM", nullable=False)
    meal_slots: Mapped[list[str]] = mapped_column(
        ARRAY(String(24)), default=lambda: ["Breakfast", "Lunch", "Dinner"], nullable=False
    )
    daily_capacity: Mapped[int] = mapped_column(Integer, default=30, nullable=False)

    # Publicly displayed food-safety details (FR-013)
    fssai_number: Mapped[str | None] = mapped_column(String(64), nullable=True)
    fssai_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    fssai_valid_until: Mapped[date | None] = mapped_column(Date, nullable=True)

    rating_avg: Mapped[Decimal] = mapped_column(Numeric(3, 2), default=Decimal("0.00"), nullable=False)
    review_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    penalty_reset_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    menu_items: Mapped[list["MenuItem"]] = relationship(back_populates="kitchen", cascade="all, delete-orphan")


class KitchenApplication(UUIDTimestampMixin, Base):
    __tablename__ = "kitchen_applications"

    kitchen_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("kitchens.id", ondelete="CASCADE"), nullable=False, index=True
    )
    status: Mapped[KitchenApplicationStatus] = mapped_column(
        enum_col(KitchenApplicationStatus),
        default=KitchenApplicationStatus.DRAFT,
        nullable=False,
    )
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reviewer_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    review_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    documents: Mapped[list["VerificationDocument"]] = relationship(
        back_populates="application", cascade="all, delete-orphan"
    )


class VerificationDocument(UUIDTimestampMixin, Base):
    __tablename__ = "verification_documents"

    application_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("kitchen_applications.id", ondelete="CASCADE"), nullable=False, index=True
    )
    doc_type: Mapped[DocumentType] = mapped_column(enum_col(DocumentType), nullable=False)
    file_key: Mapped[str] = mapped_column(Text, nullable=False)
    document_number: Mapped[str | None] = mapped_column(String(100), nullable=True)
    metadata_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    valid_until: Mapped[date | None] = mapped_column(Date, nullable=True)
    verification_status: Mapped[DocumentVerificationStatus] = mapped_column(
        enum_col(DocumentVerificationStatus),
        default=DocumentVerificationStatus.PENDING,
        nullable=False,
    )
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    application: Mapped["KitchenApplication"] = relationship(back_populates="documents")


class MenuItem(UUIDTimestampMixin, Base):
    __tablename__ = "menu_items"

    kitchen_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("kitchens.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(140), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="", nullable=False)
    image_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    price: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    category: Mapped[FoodCategory] = mapped_column(enum_col(FoodCategory), nullable=False)
    cuisine: Mapped[str] = mapped_column(String(64), nullable=False)
    is_veg: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_available: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    prep_time_mins: Mapped[int] = mapped_column(Integer, default=20, nullable=False)
    portion_info: Mapped[str] = mapped_column(String(80), default="Serves 1", nullable=False)

    # FR-019: Publication scope per order type and meal slot
    allowed_order_types: Mapped[list[str]] = mapped_column(
        ARRAY(String(24)), default=lambda: ["immediate", "scheduled", "preorder"], nullable=False
    )
    meal_slots: Mapped[list[str]] = mapped_column(
        ARRAY(String(24)), default=lambda: ["Lunch", "Dinner"], nullable=False
    )

    kitchen: Mapped["Kitchen"] = relationship(back_populates="menu_items")