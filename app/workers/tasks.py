from datetime import datetime, timezone
import uuid

from arq.connections import RedisSettings
from sqlalchemy import select

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.domain.dispatch import dispatch_next_delivery_offer, record_kitchen_incident
from app.models import (
    DeliveryOffer,
    DeliveryOfferStatus,
    KitchenIncidentType,
    Order,
    OrderEvent,
    OrderStatus,
    PaymentStatus,
    PlatformConfig,
)


async def expire_unaccepted_order(ctx, order_id: str) -> str:
    """FR-037 & FR-097: Auto-reject after 2 minutes if kitchen has not responded and log reliability incident."""
    now = datetime.now(timezone.utc)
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
        await db.commit()
        return "rejected"


async def expire_unpaid_order(ctx, order_id: str) -> str:
    """FR-045 / OQ-002 default: Auto-cancel after 5 minutes if unpaid."""
    now = datetime.now(timezone.utc)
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
        await db.commit()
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


class WorkerSettings:
    functions = [expire_unaccepted_order, expire_unpaid_order, expire_delivery_offer]
    redis_settings = RedisSettings.from_dsn(settings.redis_url)