import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.base import UUIDTimestampMixin
from app.models.users import enum_col


class NotificationCategory(StrEnum):
    ORDER = "order"
    PAYMENT = "payment"
    REFUND = "refund"
    DELIVERY = "delivery"
    SUBSCRIPTION = "subscription"
    KITCHEN = "kitchen"
    SUPPORT = "support"
    SYSTEM = "system"


class NotificationDeliveryStatus(StrEnum):
    QUEUED = "queued"
    SENT = "sent"
    FAILED = "failed"
    SKIPPED = "skipped"


class UserDeviceToken(UUIDTimestampMixin, Base):
    """FR-090 & §4.4: Registered mobile/web push tokens per user."""

    __tablename__ = "user_device_tokens"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    platform: Mapped[str] = mapped_column(String(20), nullable=False)
    token: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true", nullable=False)


class Notification(UUIDTimestampMixin, Base):
    """FR-090 to FR-093: Persistent in-app inbox + push delivery status & provider reference."""

    __tablename__ = "notifications"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    category: Mapped[NotificationCategory] = mapped_column(
        enum_col(NotificationCategory), nullable=False, index=True
    )
    is_transactional: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true", nullable=False
    )
    title: Mapped[str] = mapped_column(String(160), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    entity_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    entity_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    push_eligible: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    delivery_status: Mapped[NotificationDeliveryStatus] = mapped_column(
        enum_col(NotificationDeliveryStatus),
        default=NotificationDeliveryStatus.QUEUED,
        server_default="queued",
        nullable=False,
        index=True,
    )
    provider_reference: Mapped[str | None] = mapped_column(String(120), nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    push_delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    is_read: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)