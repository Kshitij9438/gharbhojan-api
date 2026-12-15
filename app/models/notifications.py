from datetime import datetime
from enum import StrEnum
import uuid

from sqlalchemy import Boolean, DateTime, ForeignKey, String, Text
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


class Notification(UUIDTimestampMixin, Base):
    """FR-090 to FR-093: Persistent in-app inbox + push dispatch tracking."""

    __tablename__ = "notifications"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    category: Mapped[NotificationCategory] = mapped_column(
        enum_col(NotificationCategory), nullable=False, index=True
    )
    title: Mapped[str] = mapped_column(String(160), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    entity_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    entity_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    push_eligible: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    push_delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    is_read: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)