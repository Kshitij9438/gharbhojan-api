from datetime import datetime, timezone
import secrets
import uuid

from arq.connections import RedisSettings
from sqlalchemy import select

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.domain.dispatch import dispatch_next_delivery_offer, record_kitchen_incident
from app.domain.notifications import create_notification
from app.models import (
    DeliveryOffer,
    DeliveryOfferStatus,
    KitchenIncidentType,
    Notification,
    NotificationCategory,
    Order,
    OrderEvent,
    OrderStatus,
    PaymentStatus,
    PlatformConfig,
    Refund,
    RefundStatus,
)


async def deliver_push_notification(ctx, notification_id: str) -> str:
    """FR-090: Async push adapter (swap stub with FCM/APNs/Expo Push in prod)."""
    now = datetime.now(timezone.utc)
    async with AsyncSessionLocal() as db:
        notif = (
            await db.execute(
                select(Notification).where(Notification.id == uuid.UUID(notification_id)).with_for_update()
            )
        ).scalar_one_or_none()
        if not notif or not notif.push_eligible or notif.push_delivered_at is not None:
            return "noop"
        notif.push_delivered_at = now
        await db.commit()
        return "delivered"


async def expire_unaccepted_order(ctx, order_id: str) -> str:
    """FR-037 & FR-097: Auto-reject after 2 minutes if kitchen has not responded and log reliability incident."""
    now = datetime.now(timezone.utc)
    notif_id: str | None = None
    async with AsyncSessionLocal() as db:
        order = (
            await db.execute(
                select(Order).where(Order.id == uuid.UUID(order_id)).with_for_update()
            )
        ).scalar_one_or_none()
        if not order or order.status != OrderStatus.WAITING_ACCEPTANCE:
            return "noop"
        if now < order.acceptance_deadline_at:
            return "not_yet_due"

        order.status = OrderStatus.REJECTED
        order.failure_reason = "Auto-rejected: kitchen did not respond within 2 minutes"
        db.add(
            OrderEvent(
                order_id=order.id,
                status=OrderStatus.REJECTED,
                actor_role="system",
                note=order.failure_reason,
            )
        )
        cfg = (await db.execute(select(PlatformConfig).where(PlatformConfig.key == "default"))).scalar_one()
        await record_kitchen_incident(
            db,
            kitchen_id=order.kitchen_id,
            order_id=order.id,
            incident_type=KitchenIncidentType.ACCEPTANCE_TIMEOUT,
            cfg=cfg,
        )
        notif = await create_notification(
            db,
            user_id=order.customer_id,
            category=NotificationCategory.ORDER,
            title=f"Order {order.order_code} expired",
            body="The kitchen did not respond within 2 minutes. No payment was taken.",
            entity_type="order",
            entity_id=str(order.id),
        )
        if notif.push_eligible:
            notif_id = str(notif.id)
        await db.commit()

    if notif_id and ctx.get("redis"):
        await ctx["redis"].enqueue_job("deliver_push_notification", notif_id)
    return "rejected"


async def expire_unpaid_order(ctx, order_id: str) -> str:
    """FR-045 / OQ-002 default: Auto-cancel after 5 minutes if unpaid."""
    now = datetime.now(timezone.utc)
    notif_id: str | None = None
    async with AsyncSessionLocal() as db:
        order = (
            await db.execute(
                select(Order).where(Order.id == uuid.UUID(order_id)).with_for_update()
            )
        ).scalar_one_or_none()
        if not order or order.status != OrderStatus.PAYMENT_PENDING:
            return "noop"
        if order.payment_deadline_at and now < order.payment_deadline_at:
            return "not_yet_due"

        order.status = OrderStatus.CANCELLED
        order.payment_status = PaymentStatus.EXPIRED
        order.failure_reason = "Auto-cancelled: 5-minute payment window expired"
        db.add(
            OrderEvent(
                order_id=order.id,
                status=OrderStatus.CANCELLED,
                actor_role="system",
                note=order.failure_reason,
            )
        )
        notif = await create_notification(
            db,
            user_id=order.customer_id,
            category=NotificationCategory.PAYMENT,
            title=f"Order {order.order_code} cancelled",
            body="The 5-minute payment window expired before payment was completed.",
            entity_type="order",
            entity_id=str(order.id),
        )
        if notif.push_eligible:
            notif_id = str(notif.id)
        await db.commit()

    if notif_id and ctx.get("redis"):
        await ctx["redis"].enqueue_job("deliver_push_notification", notif_id)
    return "expired"


async def expire_delivery_offer(ctx, offer_id: str) -> str:
    """FR-060: On partner offer timeout, expire offer and retry next eligible partner."""
    now = datetime.now(timezone.utc)
    async with AsyncSessionLocal() as db:
        offer = (
            await db.execute(
                select(DeliveryOffer).where(DeliveryOffer.id == uuid.UUID(offer_id)).with_for_update()
            )
        ).scalar_one_or_none()
        if not offer or offer.status != DeliveryOfferStatus.PENDING or now < offer.expires_at:
            return "noop"

        offer.status = DeliveryOfferStatus.EXPIRED
        offer.responded_at = now

        order = (
            await db.execute(select(Order).where(Order.id == offer.order_id).with_for_update())
        ).scalar_one()
        cfg = (await db.execute(select(PlatformConfig).where(PlatformConfig.key == "default"))).scalar_one()
        await dispatch_next_delivery_offer(db, order=order, cfg=cfg, arq_pool=ctx.get("redis"))
        await db.commit()
        return "expired_and_retried"


async def process_refund(ctx, refund_id: str) -> str:
    """FR-048, FR-070, FR-072: Execute refund via provider adapter and notify customer."""
    now = datetime.now(timezone.utc)
    notif_id: str | None = None
    async with AsyncSessionLocal() as db:
        refund = (
            await db.execute(
                select(Refund).where(Refund.id == uuid.UUID(refund_id)).with_for_update()
            )
        ).scalar_one_or_none()
        if not refund or refund.status != RefundStatus.INITIATED:
            return "noop"

        refund.provider_refund_ref = f"RFND_DEV_{secrets.token_hex(6).upper()}"
        refund.status = RefundStatus.COMPLETED
        refund.processed_at = now

        customer_id: uuid.UUID | None = None
        if refund.order_id is not None:
            order = (await db.execute(select(Order).where(Order.id == refund.order_id))).scalar_one()
            customer_id = order.customer_id
            db.add(
                OrderEvent(
                    order_id=order.id,
                    status=order.status,
                    actor_role="payment_gateway",
                    note=f"Refund of ₹{refund.amount} completed (ref: {refund.provider_refund_ref})",
                )
            )
        elif refund.subscription_id is not None:
            from app.models import CustomerSubscription

            sub = (
                await db.execute(
                    select(CustomerSubscription).where(CustomerSubscription.id == refund.subscription_id)
                )
            ).scalar_one()
            customer_id = sub.customer_id

        if customer_id is not None:
            notif = await create_notification(
                db,
                user_id=customer_id,
                category=NotificationCategory.REFUND,
                title=f"Refund of ₹{refund.amount} completed",
                body=f"Reference {refund.provider_refund_ref}: {refund.reason}",
                entity_type="refund",
                entity_id=str(refund.id),
            )
            if notif.push_eligible:
                notif_id = str(notif.id)

        await db.commit()

    if notif_id and ctx.get("redis"):
        await ctx["redis"].enqueue_job("deliver_push_notification", notif_id)
    return "completed"


class WorkerSettings:
    functions = [
        expire_unaccepted_order,
        expire_unpaid_order,
        expire_delivery_offer,
        process_refund,
        deliver_push_notification,
    ]
    redis_settings = RedisSettings.from_dsn(settings.redis_url)