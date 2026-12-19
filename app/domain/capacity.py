import uuid
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    CustomerSubscription,
    FulfilmentStatus,
    Order,
    OrderStatus,
    SubscriptionFulfilment,
    SubscriptionStatus,
)


async def count_kitchen_daily_load(
    db: AsyncSession,
    *,
    kitchen_id: uuid.UUID,
    service_date: date,
) -> int:
    """
    FR-017: Count active orders plus undispatched subscription meals for a kitchen's
    IST service_date so subscriptions cannot overrun daily_capacity.
    """
    order_count = (
        await db.execute(
            select(func.count(Order.id)).where(
                Order.kitchen_id == kitchen_id,
                Order.service_date == service_date,
                Order.status.notin_([OrderStatus.REJECTED, OrderStatus.CANCELLED]),
            )
        )
    ).scalar_one()

    undispatched_sub_meals = (
        await db.execute(
            select(func.count(SubscriptionFulfilment.id))
            .join(CustomerSubscription, SubscriptionFulfilment.subscription_id == CustomerSubscription.id)
            .where(
                SubscriptionFulfilment.kitchen_id == kitchen_id,
                SubscriptionFulfilment.scheduled_date == service_date,
                SubscriptionFulfilment.order_id.is_(None),
                SubscriptionFulfilment.status.in_(
                    [FulfilmentStatus.SCHEDULED, FulfilmentStatus.PAUSED]
                ),
                CustomerSubscription.status.in_(
                    [SubscriptionStatus.ACTIVE, SubscriptionStatus.PAUSED]
                ),
            )
        )
    ).scalar_one()

    return int(order_count) + int(undispatched_sub_meals)