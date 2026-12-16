import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Notification, NotificationCategory, NotificationDeliveryStatus, User


async def create_notification(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    category: NotificationCategory,
    title: str,
    body: str,
    entity_type: str | None = None,
    entity_id: str | None = None,
    is_transactional: bool = True,
) -> Notification:
    """FR-092: Optional preferences never suppress transactional alerts."""
    if is_transactional:
        push_eligible = True
    else:
        user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
        push_eligible = bool(user and user.notifications_enabled)
        if category == NotificationCategory.SUBSCRIPTION and user and not user.subscription_reminders:
            push_eligible = False

    notif = Notification(
        user_id=user_id,
        category=category,
        is_transactional=is_transactional,
        title=title,
        body=body,
        entity_type=entity_type,
        entity_id=entity_id,
        push_eligible=push_eligible,
        delivery_status=(
            NotificationDeliveryStatus.QUEUED if push_eligible else NotificationDeliveryStatus.SKIPPED
        ),
    )
    db.add(notif)
    await db.flush()
    return notif


async def enqueue_push_deliveries(arq_pool, notifications: list[Notification]) -> None:
    """Call AFTER db.commit() to dispatch push notifications without transaction races."""
    if arq_pool is None:
        return
    for notif in notifications:
        if notif.push_eligible:
            await arq_pool.enqueue_job("deliver_push_notification", str(notif.id))