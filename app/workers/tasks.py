import uuid
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from arq import cron
from arq.connections import RedisSettings
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.idempotency import purge_expired_idempotency_keys
from app.core.logging import configure_logging
from app.core.security import purge_expired_auth_artifacts
from app.domain.config import get_or_create_platform_config
from app.domain.dispatch import (
    DeferredJob,
    dispatch_next_delivery_offer,
    dispatch_waiting_orders,
    enqueue_deferred_jobs,
    record_kitchen_incident,
)
from app.domain.geo import (
    WEEKDAY_NAMES,
    is_fssai_valid,
    is_slot_ready_for_dispatch,
    is_within_operating_hours,
    ist_now,
    ist_today,
)
from app.domain.notifications import create_notification
from app.domain.refunds import create_capped_order_refund, expire_pending_payments
from app.domain.subscriptions import (
    cancel_subscription_and_queue_refunds,
    materialize_fulfilment_order,
    maybe_complete_subscription,
    reconcile_failed_subscription_order,
    remaining_refundable_amount,
    remaining_target_refundable_amount,
)
from app.integrations import ProviderError, get_payment_provider, get_push_provider
from app.models import (
    AccountStatus,
    CustomerSubscription,
    DeliveryOffer,
    DeliveryOfferStatus,
    FulfilmentStatus,
    Kitchen,
    KitchenApplicationStatus,
    KitchenIncidentType,
    Notification,
    NotificationCategory,
    NotificationDeliveryStatus,
    Order,
    OrderEvent,
    OrderStatus,
    Payment,
    PaymentMethod,
    PaymentStatus,
    Refund,
    RefundStatus,
    SubscriptionFulfilment,
    SubscriptionPaymentOption,
    SubscriptionStatus,
    User,
    UserDeviceToken,
    UserRole,
)

MAX_OUTBOX_ATTEMPTS = 5
BACKOFF_SCHEDULE_SECONDS = (30, 120, 600, 1800)


def _backoff_seconds(attempt_count: int) -> int:
    idx = max(0, min(attempt_count - 1, len(BACKOFF_SCHEDULE_SECONDS) - 1))
    return BACKOFF_SCHEDULE_SECONDS[idx]


async def worker_startup(ctx) -> None:
    configure_logging(level=settings.log_level, log_format=settings.log_format)


async def deliver_push_notification(ctx, notification_id: str) -> str:
    """FR-090 & FR-093: Deliver push via PushProvider, deactivate dead tokens, and schedule backoff on transient errors."""
    now = datetime.now(UTC)
    async with AsyncSessionLocal() as db:
        notif = (
            await db.execute(
                select(Notification).where(Notification.id == uuid.UUID(notification_id)).with_for_update()
            )
        ).scalar_one_or_none()
        if not notif or not notif.push_eligible or notif.delivery_status == NotificationDeliveryStatus.SENT:
            return "noop"

        notif.attempt_count += 1
        tokens = (
            await db.execute(
                select(UserDeviceToken).where(
                    UserDeviceToken.user_id == notif.user_id,
                    UserDeviceToken.is_active.is_(True),
                )
            )
        ).scalars().all()

        if not tokens:
            notif.delivery_status = NotificationDeliveryStatus.FAILED
            notif.failure_reason = "No active push device token registered for user"
            notif.next_retry_at = None
            await db.commit()
            return "failed_no_device"

        data_payload: dict[str, str] = {"notification_id": str(notif.id), "category": notif.category.value}
        if notif.entity_type:
            data_payload["entity_type"] = notif.entity_type
        if notif.entity_id:
            data_payload["entity_id"] = notif.entity_id

        try:
            result = await get_push_provider().send(
                tokens=[t.token for t in tokens],
                title=notif.title,
                body=notif.body,
                data=data_payload,
            )
        except ProviderError as exc:
            if exc.retryable and notif.attempt_count < MAX_OUTBOX_ATTEMPTS:
                notif.delivery_status = NotificationDeliveryStatus.QUEUED
                notif.failure_reason = exc.message
                notif.next_retry_at = now + timedelta(seconds=_backoff_seconds(notif.attempt_count))
                await db.commit()
                return "retry_scheduled"
            notif.delivery_status = NotificationDeliveryStatus.FAILED
            notif.failure_reason = exc.message
            notif.next_retry_at = None
            await db.commit()
            return "failed"

        if result.invalid_tokens:
            invalid_set = set(result.invalid_tokens)
            for token_row in tokens:
                if token_row.token in invalid_set:
                    token_row.is_active = False

        if result.delivered_tokens:
            notif.delivery_status = NotificationDeliveryStatus.SENT
            notif.provider_reference = result.provider_reference
            notif.failure_reason = None
            notif.next_retry_at = None
            notif.push_delivered_at = now
            await db.commit()
            return "delivered"

        if result.retryable_errors and notif.attempt_count < MAX_OUTBOX_ATTEMPTS:
            notif.delivery_status = NotificationDeliveryStatus.QUEUED
            notif.failure_reason = "; ".join(result.retryable_errors)
            notif.next_retry_at = now + timedelta(seconds=_backoff_seconds(notif.attempt_count))
            await db.commit()
            return "retry_scheduled"

        notif.delivery_status = NotificationDeliveryStatus.FAILED
        notif.failure_reason = "; ".join(
            result.permanent_errors or result.retryable_errors or ["Push provider rejected device token"]
        )
        notif.next_retry_at = None
        await db.commit()
        return "failed_invalid_token" if result.invalid_tokens else "failed"


async def expire_unaccepted_order(ctx, order_id: str) -> str:
    """FR-037 & FR-097: Auto-reject after 2 minutes; refund paid orders & reconcile subscriptions without penalizing kitchen."""
    now = datetime.now(UTC)
    notifs: list[Notification] = []
    refund_ids: list[str] = []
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
        await expire_pending_payments(db, order_id=order.id)

        is_sub_order, refund_id = await reconcile_failed_subscription_order(
            db,
            order=order,
            target_status=FulfilmentStatus.MISSED,
            reason="Auto-refund: kitchen did not respond to subscription meal within 2 minutes",
            issue_refund=True,
        )
        if not is_sub_order and order.payment_status == PaymentStatus.PAID:
            refund_id = await create_capped_order_refund(
                db,
                order=order,
                reason="Auto-refund: kitchen did not respond within 2 minutes",
            )
        if refund_id:
            refund_ids.append(refund_id)

        db.add(
            OrderEvent(
                order_id=order.id,
                status=OrderStatus.REJECTED,
                actor_role="system",
                note=order.failure_reason + (" (full refund initiated)" if refund_id else ""),
            )
        )
        if not is_sub_order:
            cfg = await get_or_create_platform_config(db)
            await record_kitchen_incident(
                db,
                kitchen_id=order.kitchen_id,
                order_id=order.id,
                incident_type=KitchenIncidentType.ACCEPTANCE_TIMEOUT,
                cfg=cfg,
                out_notifications=notifs,
                out_refund_ids=refund_ids,
            )
        notifs.append(
            await create_notification(
                db,
                user_id=order.customer_id,
                category=NotificationCategory.ORDER,
                title=f"Order {order.order_code} expired",
                body=(
                    "The kitchen did not respond within 2 minutes. "
                    + ("Full refund initiated." if refund_id else "No payment was taken.")
                ),
                entity_type="order",
                entity_id=str(order.id),
                is_transactional=True,
            )
        )
        await db.commit()

    if ctx.get("redis"):
        for rid in refund_ids:
            await ctx["redis"].enqueue_job("process_refund", rid)
        for n in notifs:
            if n.push_eligible:
                await ctx["redis"].enqueue_job("deliver_push_notification", str(n.id))
    return "rejected"


async def expire_unpaid_order(ctx, order_id: str) -> str:
    """FR-045 / OQ-002 default: Auto-cancel after 5 minutes if unpaid."""
    now = datetime.now(UTC)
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
        await expire_pending_payments(db, order_id=order.id)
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
            is_transactional=True,
        )
        if notif.push_eligible:
            notif_id = str(notif.id)
        await db.commit()

    if notif_id and ctx.get("redis"):
        await ctx["redis"].enqueue_job("deliver_push_notification", notif_id)
    return "expired"


async def expire_unpaid_subscription(ctx, subscription_id: str) -> str:
    """Expire abandoned pending_payment subscriptions to release plan capacity."""
    now = datetime.now(UTC)
    notif_id: str | None = None
    async with AsyncSessionLocal() as db:
        sub = (
            await db.execute(
                select(CustomerSubscription)
                .where(CustomerSubscription.id == uuid.UUID(subscription_id))
                .with_for_update()
            )
        ).scalar_one_or_none()
        if not sub or sub.status != SubscriptionStatus.PENDING_PAYMENT:
            return "noop"
        if sub.payment_deadline_at and now < sub.payment_deadline_at:
            return "not_yet_due"

        sub.status = SubscriptionStatus.EXPIRED

        fulfilments = (
            await db.execute(
                select(SubscriptionFulfilment).where(SubscriptionFulfilment.subscription_id == sub.id)
            )
        ).scalars().all()
        for f in fulfilments:
            if f.status == FulfilmentStatus.SCHEDULED:
                f.status = FulfilmentStatus.CANCELLED

        payments = (
            await db.execute(
                select(Payment).where(
                    Payment.subscription_id == sub.id,
                    Payment.status == PaymentStatus.PENDING,
                )
            )
        ).scalars().all()
        for p in payments:
            p.status = PaymentStatus.EXPIRED

        notif = await create_notification(
            db,
            user_id=sub.customer_id,
            category=NotificationCategory.SUBSCRIPTION,
            title=f"Subscription payment expired: {sub.plan_title_snapshot}",
            body="Payment was not completed in time. Your slot has been released.",
            entity_type="subscription",
            entity_id=str(sub.id),
            is_transactional=True,
        )
        if notif.push_eligible:
            notif_id = str(notif.id)
        await db.commit()

    if notif_id and ctx.get("redis"):
        await ctx["redis"].enqueue_job("deliver_push_notification", notif_id)
    return "expired"


async def expire_unpaid_fulfilment(ctx, fulfilment_id: str) -> str:
    """Expire abandoned per-meal UPI payment intents after upi_payment_seconds."""
    now = datetime.now(UTC)
    notif_id: str | None = None
    async with AsyncSessionLocal() as db:
        sub_id = (
            await db.execute(
                select(SubscriptionFulfilment.subscription_id).where(
                    SubscriptionFulfilment.id == uuid.UUID(fulfilment_id)
                )
            )
        ).scalar_one_or_none()
        if sub_id is None:
            return "noop"

        sub = (
            await db.execute(
                select(CustomerSubscription)
                .where(CustomerSubscription.id == sub_id)
                .with_for_update()
            )
        ).scalar_one()
        fulfilment = (
            await db.execute(
                select(SubscriptionFulfilment)
                .where(SubscriptionFulfilment.id == uuid.UUID(fulfilment_id))
                .with_for_update()
            )
        ).scalar_one_or_none()
        if not fulfilment or fulfilment.payment_status != PaymentStatus.PENDING:
            return "noop"
        if fulfilment.payment_deadline_at and now < fulfilment.payment_deadline_at:
            return "not_yet_due"

        fulfilment.payment_status = PaymentStatus.EXPIRED
        pending_pays = (
            await db.execute(
                select(Payment).where(
                    Payment.fulfilment_id == fulfilment.id,
                    Payment.status == PaymentStatus.PENDING,
                )
            )
        ).scalars().all()
        for p in pending_pays:
            p.status = PaymentStatus.EXPIRED

        notif = await create_notification(
            db,
            user_id=sub.customer_id,
            category=NotificationCategory.PAYMENT,
            title=f"Meal payment expired ({fulfilment.meal_slot})",
            body=f"UPI payment window for {fulfilment.scheduled_date.isoformat()} expired. Please retry or select COD.",
            entity_type="subscription_fulfilment",
            entity_id=str(fulfilment.id),
            is_transactional=True,
        )
        if notif.push_eligible:
            notif_id = str(notif.id)
        await db.commit()

    if notif_id and ctx.get("redis"):
        await ctx["redis"].enqueue_job("deliver_push_notification", notif_id)
    return "expired"


async def expire_delivery_offer(ctx, offer_id: str) -> str:
    """FR-060: On partner offer timeout, expire offer and retry next eligible partner."""
    now = datetime.now(UTC)
    partner_notifs: list[Notification] = []
    deferred_jobs: list[DeferredJob] = []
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
        cfg = await get_or_create_platform_config(db)
        await dispatch_next_delivery_offer(
            db,
            order=order,
            cfg=cfg,
            out_notifications=partner_notifs,
            out_deferred_jobs=deferred_jobs,
        )
        await db.commit()

    await enqueue_deferred_jobs(ctx.get("redis"), deferred_jobs)
    if ctx.get("redis"):
        for n in partner_notifs:
            if n.push_eligible:
                await ctx["redis"].enqueue_job("deliver_push_notification", str(n.id))
    return "expired_and_retried"


async def process_refund(ctx, refund_id: str) -> str:
    """FR-048, FR-070, FR-072: Execute refund via PaymentProvider with exponential backoff & admin failure alerts."""
    now = datetime.now(UTC)
    notif_ids: list[str] = []
    async with AsyncSessionLocal() as db:
        refund = (
            await db.execute(
                select(Refund).where(Refund.id == uuid.UUID(refund_id)).with_for_update()
            )
        ).scalar_one_or_none()
        if not refund or refund.status != RefundStatus.INITIATED:
            return "noop"

        provider_payment_ref = ""
        if refund.payment_id is not None:
            pay = (
                await db.execute(select(Payment).where(Payment.id == refund.payment_id))
            ).scalar_one_or_none()
            if pay and pay.provider_reference:
                provider_payment_ref = pay.provider_reference
        if not provider_payment_ref:
            provider_payment_ref = f"PAYMENT_{refund.payment_id or refund.id}"

        refund.attempt_count += 1
        try:
            res = await get_payment_provider().create_refund(
                provider_payment_ref=provider_payment_ref,
                amount=refund.amount,
                reason=refund.reason,
                idempotency_key=f"refund:{refund.id}",
            )
        except ProviderError as exc:
            if exc.retryable and refund.attempt_count < MAX_OUTBOX_ATTEMPTS:
                refund.failure_detail = exc.message
                refund.next_retry_at = now + timedelta(seconds=_backoff_seconds(refund.attempt_count))
                await db.commit()
                return "retry_scheduled"

            refund.status = RefundStatus.FAILED
            refund.failure_detail = exc.message
            refund.next_retry_at = None
            admin_ids = (
                await db.execute(
                    select(User.id).where(User.role == UserRole.ADMIN, User.status == AccountStatus.ACTIVE)
                )
            ).scalars().all()
            for admin_id in admin_ids:
                alert = await create_notification(
                    db,
                    user_id=admin_id,
                    category=NotificationCategory.REFUND,
                    title=f"Refund failed (₹{refund.amount})",
                    body=f"Refund {refund.id} failed after {refund.attempt_count} attempt(s): {exc.message}",
                    entity_type="refund_failed",
                    entity_id=str(refund.id),
                    is_transactional=True,
                )
                if alert.push_eligible:
                    notif_ids.append(str(alert.id))
            await db.commit()
            if ctx.get("redis"):
                for nid in notif_ids:
                    await ctx["redis"].enqueue_job("deliver_push_notification", nid)
            return "failed"

        refund.provider_refund_ref = res.provider_refund_ref
        refund.status = RefundStatus.COMPLETED
        refund.processed_at = now
        refund.next_retry_at = None
        refund.failure_detail = None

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
            sub = (
                await db.execute(
                    select(CustomerSubscription).where(CustomerSubscription.id == refund.subscription_id)
                )
            ).scalar_one()
            customer_id = sub.customer_id
        elif refund.fulfilment_id is not None:
            fulfilment = (
                await db.execute(
                    select(SubscriptionFulfilment).where(SubscriptionFulfilment.id == refund.fulfilment_id)
                )
            ).scalar_one()
            sub = (
                await db.execute(
                    select(CustomerSubscription).where(CustomerSubscription.id == fulfilment.subscription_id)
                )
            ).scalar_one()
            customer_id = sub.customer_id
            if fulfilment.order_id is not None:
                linked_order = (
                    await db.execute(select(Order).where(Order.id == fulfilment.order_id))
                ).scalar_one_or_none()
                if linked_order is not None:
                    db.add(
                        OrderEvent(
                            order_id=linked_order.id,
                            status=linked_order.status,
                            actor_role="payment_gateway",
                            note=f"Subscription meal refund of ₹{refund.amount} completed (ref: {refund.provider_refund_ref})",
                        )
                    )

        if customer_id is not None:
            notif = await create_notification(
                db,
                user_id=customer_id,
                category=NotificationCategory.REFUND,
                title=f"Refund of ₹{refund.amount} completed",
                body=f"Reference {refund.provider_refund_ref}: {refund.reason}",
                entity_type="refund",
                entity_id=str(refund.id),
                is_transactional=True,
            )
            if notif.push_eligible:
                notif_ids.append(str(notif.id))

        await db.commit()

    if ctx.get("redis"):
        for nid in notif_ids:
            await ctx["redis"].enqueue_job("deliver_push_notification", nid)
    return "completed"


async def send_upcoming_meal_reminders(ctx, *, now_ist: datetime | None = None) -> int:
    """FR-056: Send one reminder per scheduled subscription meal inside the IST lead window."""
    current_ist = now_ist or ist_now()
    today_ist = current_ist.date()
    current_time_ist = current_ist.time()
    sent = 0
    notif_ids: list[str] = []

    async with AsyncSessionLocal() as db:
        cfg = await get_or_create_platform_config(db)
        rows = (
            await db.execute(
                select(SubscriptionFulfilment, CustomerSubscription, Kitchen)
                .join(CustomerSubscription, SubscriptionFulfilment.subscription_id == CustomerSubscription.id)
                .join(Kitchen, SubscriptionFulfilment.kitchen_id == Kitchen.id)
                .where(
                    SubscriptionFulfilment.scheduled_date == today_ist,
                    SubscriptionFulfilment.status == FulfilmentStatus.SCHEDULED,
                    SubscriptionFulfilment.order_id.is_(None),
                    CustomerSubscription.status == SubscriptionStatus.ACTIVE,
                    Kitchen.application_status == KitchenApplicationStatus.APPROVED,
                    Kitchen.is_active.is_(True),
                )
            )
        ).all()

        for fulfilment, sub, kitchen in rows:
            if not is_slot_ready_for_dispatch(
                fulfilment.meal_slot,
                current_time_ist,
                lead_minutes=cfg.subscription_dispatch_lead_minutes,
            ):
                continue

            already_sent = (
                await db.execute(
                    select(Notification.id).where(
                        Notification.entity_type == "subscription_reminder",
                        Notification.entity_id == str(fulfilment.id),
                    )
                )
            ).scalars().first()
            if already_sent:
                continue

            needs_payment = (
                sub.payment_option == SubscriptionPaymentOption.PER_MEAL
                and fulfilment.payment_status not in (PaymentStatus.PAID, PaymentStatus.COD_SELECTED)
            )
            body = (
                f"Complete payment for your upcoming {fulfilment.meal_slot} meal from {kitchen.name} "
                f"({sub.plan_title_snapshot})."
                if needs_payment
                else f"{kitchen.name} will be preparing your {fulfilment.meal_slot} meal "
                f"({sub.plan_title_snapshot}) for {today_ist.isoformat()}."
            )
            notif = await create_notification(
                db,
                user_id=sub.customer_id,
                category=NotificationCategory.SUBSCRIPTION,
                title=f"Upcoming {fulfilment.meal_slot} meal today",
                body=body,
                entity_type="subscription_reminder",
                entity_id=str(fulfilment.id),
                is_transactional=False,
            )
            if notif.push_eligible:
                notif_ids.append(str(notif.id))
            sent += 1

        await db.commit()

    if ctx.get("redis"):
        for nid in notif_ids:
            await ctx["redis"].enqueue_job("deliver_push_notification", nid)
    return sent


async def auto_dispatch_due_fulfilments(ctx, *, now_ist: datetime | None = None) -> int:
    """Dispatch today's paid meals ONLY inside the slot lead window when kitchen is open & within operating hours."""
    current_ist = now_ist or ist_now()
    today_ist = current_ist.date()
    today_name = WEEKDAY_NAMES[today_ist.weekday()]
    current_time_ist = current_ist.time()

    dispatched = 0
    defer_order_ids: list[tuple[str, int]] = []
    notif_ids: list[str] = []

    async with AsyncSessionLocal() as db:
        cfg = await get_or_create_platform_config(db)
        due_pairs = (
            await db.execute(
                select(SubscriptionFulfilment.id, SubscriptionFulfilment.subscription_id)
                .join(CustomerSubscription, SubscriptionFulfilment.subscription_id == CustomerSubscription.id)
                .join(Kitchen, SubscriptionFulfilment.kitchen_id == Kitchen.id)
                .where(
                    SubscriptionFulfilment.scheduled_date == today_ist,
                    SubscriptionFulfilment.status == FulfilmentStatus.SCHEDULED,
                    SubscriptionFulfilment.order_id.is_(None),
                    CustomerSubscription.status == SubscriptionStatus.ACTIVE,
                    Kitchen.application_status == KitchenApplicationStatus.APPROVED,
                    Kitchen.is_active.is_(True),
                    Kitchen.is_open.is_(True),
                )
            )
        ).all()

        for fid, sid in due_pairs:
            sub = (
                await db.execute(
                    select(CustomerSubscription)
                    .where(CustomerSubscription.id == sid)
                    .with_for_update(skip_locked=True)
                )
            ).scalar_one_or_none()
            if not sub or sub.status != SubscriptionStatus.ACTIVE:
                continue

            fulfilment = (
                await db.execute(
                    select(SubscriptionFulfilment)
                    .where(SubscriptionFulfilment.id == fid)
                    .with_for_update(skip_locked=True)
                )
            ).scalar_one_or_none()
            if not fulfilment or fulfilment.status != FulfilmentStatus.SCHEDULED or fulfilment.order_id is not None:
                continue

            if not is_slot_ready_for_dispatch(
                fulfilment.meal_slot,
                current_time_ist,
                lead_minutes=cfg.subscription_dispatch_lead_minutes,
            ):
                continue

            kitchen = (await db.execute(select(Kitchen).where(Kitchen.id == fulfilment.kitchen_id))).scalar_one()
            if (
                not kitchen.is_active
                or not kitchen.is_open
                or not is_fssai_valid(kitchen.fssai_valid_until)
                or today_name not in (kitchen.operating_days or [])
                or not is_within_operating_hours(kitchen.operating_hours, current_time_ist)
            ):
                continue

            if sub.payment_option == SubscriptionPaymentOption.PER_MEAL and fulfilment.payment_status not in (
                PaymentStatus.PAID,
                PaymentStatus.COD_SELECTED,
            ):
                continue

            order, notifs = await materialize_fulfilment_order(
                db,
                fulfilment=fulfilment,
                sub=sub,
                kitchen=kitchen,
                cfg=cfg,
                actor=None,
            )
            dispatched += 1
            if not cfg.subscription_auto_confirm:
                defer_order_ids.append((str(order.id), cfg.kitchen_accept_seconds))
            for n in notifs:
                if n.push_eligible:
                    notif_ids.append(str(n.id))

        await db.commit()

    if ctx.get("redis"):
        for oid, delay_sec in defer_order_ids:
            await ctx["redis"].enqueue_job(
                "expire_unaccepted_order", oid, _defer_by=timedelta(seconds=delay_sec)
            )
        for nid in notif_ids:
            await ctx["redis"].enqueue_job("deliver_push_notification", nid)
    return dispatched


async def resolve_missed_fulfilments(ctx) -> int:
    """Mark past-dated SCHEDULED meals MISSED and auto-refund prepaid meals (kitchen was never credited upfront)."""
    today_ist = ist_today()
    refund_ids: list[str] = []
    notif_ids: list[str] = []
    resolved = 0

    async with AsyncSessionLocal() as db:
        missed_pairs = (
            await db.execute(
                select(SubscriptionFulfilment.id, SubscriptionFulfilment.subscription_id).where(
                    SubscriptionFulfilment.status == FulfilmentStatus.SCHEDULED,
                    SubscriptionFulfilment.scheduled_date < today_ist,
                    SubscriptionFulfilment.order_id.is_(None),
                )
            )
        ).all()

        for fid, sid in missed_pairs:
            sub = (
                await db.execute(
                    select(CustomerSubscription)
                    .where(CustomerSubscription.id == sid)
                    .options(selectinload(CustomerSubscription.fulfilments))
                    .with_for_update(skip_locked=True)
                )
            ).scalar_one_or_none()
            if not sub:
                continue

            fulfilment = (
                await db.execute(
                    select(SubscriptionFulfilment)
                    .where(SubscriptionFulfilment.id == fid)
                    .with_for_update(skip_locked=True)
                )
            ).scalar_one_or_none()
            if not fulfilment or fulfilment.status != FulfilmentStatus.SCHEDULED or fulfilment.order_id is not None:
                continue

            fulfilment.status = FulfilmentStatus.MISSED
            fulfilment.payment_deadline_at = None
            for f in sub.fulfilments:
                if f.id == fulfilment.id:
                    f.status = FulfilmentStatus.MISSED
            resolved += 1

            pending_pays = (
                await db.execute(
                    select(Payment).where(
                        Payment.fulfilment_id == fulfilment.id,
                        Payment.status == PaymentStatus.PENDING,
                    )
                )
            ).scalars().all()
            for p in pending_pays:
                p.status = PaymentStatus.EXPIRED

            refund_amount: Decimal | None = None
            if sub.payment_option == SubscriptionPaymentOption.PER_MEAL:
                paid_pay = (
                    await db.execute(
                        select(Payment).where(
                            Payment.fulfilment_id == fulfilment.id,
                            Payment.status == PaymentStatus.PAID,
                            Payment.method == PaymentMethod.UPI,
                        )
                    )
                ).scalars().first()
                if paid_pay:
                    pay_rem = await remaining_refundable_amount(db, paid_pay)
                    target_rem = await remaining_target_refundable_amount(
                        db, max_amount=paid_pay.amount, fulfilment_id=fulfilment.id
                    )
                    amt = min(paid_pay.amount, pay_rem, target_rem)
                    if amt > Decimal("0.00"):
                        refund = Refund(
                            fulfilment_id=fulfilment.id,
                            payment_id=paid_pay.id,
                            amount=amt,
                            reason=f"Auto-refund for missed prepaid meal ({fulfilment.scheduled_date.isoformat()} {fulfilment.meal_slot})",
                        )
                        db.add(refund)
                        await db.flush()
                        refund_ids.append(str(refund.id))
                        refund_amount = amt
            else:
                paid_sub_pay = (
                    await db.execute(
                        select(Payment).where(
                            Payment.subscription_id == sub.id,
                            Payment.status == PaymentStatus.PAID,
                        )
                    )
                ).scalars().first()
                total_meals = len(sub.fulfilments)
                if paid_sub_pay and total_meals > 0:
                    ratio = Decimal("1") / Decimal(total_meals)
                    raw_amt = (sub.price_snapshot * ratio).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                    pay_rem = await remaining_refundable_amount(db, paid_sub_pay)
                    target_rem = await remaining_target_refundable_amount(
                        db, max_amount=raw_amt, fulfilment_id=fulfilment.id
                    )
                    amt = min(raw_amt, pay_rem, target_rem)
                    if amt > Decimal("0.00"):
                        refund = Refund(
                            fulfilment_id=fulfilment.id,
                            payment_id=paid_sub_pay.id,
                            amount=amt,
                            reason=f"Auto-refund for missed full-plan meal ({fulfilment.scheduled_date.isoformat()} {fulfilment.meal_slot})",
                        )
                        db.add(refund)
                        await db.flush()
                        refund_ids.append(str(refund.id))
                        refund_amount = amt

            maybe_complete_subscription(sub)

            notif = await create_notification(
                db,
                user_id=sub.customer_id,
                category=NotificationCategory.SUBSCRIPTION,
                title=f"Missed meal ({fulfilment.scheduled_date.isoformat()} {fulfilment.meal_slot})",
                body=(
                    f"Your {sub.plan_title_snapshot} meal was not fulfilled."
                    + (f" Auto-refund of ₹{refund_amount} initiated." if refund_amount else "")
                ),
                entity_type="subscription_fulfilment",
                entity_id=str(fulfilment.id),
                is_transactional=True,
            )
            if notif.push_eligible:
                notif_ids.append(str(notif.id))

        await db.commit()

    if ctx.get("redis"):
        for rid in refund_ids:
            await ctx["redis"].enqueue_job("process_refund", rid)
        for nid in notif_ids:
            await ctx["redis"].enqueue_job("deliver_push_notification", nid)
    return resolved


async def expire_paused_subscriptions(ctx, *, now_utc: datetime | None = None) -> int:
    """Auto-cancel subscriptions paused beyond max_subscription_pause_days, releasing capacity & refunding."""
    now = now_utc or datetime.now(UTC)
    expired_count = 0
    refund_ids: list[str] = []
    notifs: list[Notification] = []

    async with AsyncSessionLocal() as db:
        cfg = await get_or_create_platform_config(db)
        cutoff = now - timedelta(days=cfg.max_subscription_pause_days)
        stale_ids = (
            await db.execute(
                select(CustomerSubscription.id).where(
                    CustomerSubscription.status == SubscriptionStatus.PAUSED,
                    CustomerSubscription.paused_at.is_not(None),
                    CustomerSubscription.paused_at <= cutoff,
                )
            )
        ).scalars().all()

        for sid in stale_ids:
            sub = (
                await db.execute(
                    select(CustomerSubscription)
                    .where(CustomerSubscription.id == sid)
                    .options(selectinload(CustomerSubscription.fulfilments))
                    .with_for_update(skip_locked=True)
                )
            ).scalar_one_or_none()
            if (
                not sub
                or sub.status != SubscriptionStatus.PAUSED
                or sub.paused_at is None
                or sub.paused_at > cutoff
            ):
                continue

            sub_refund_ids, sub_notifs = await cancel_subscription_and_queue_refunds(
                db,
                sub=sub,
                reason_prefix=f"Auto-cancelled: pause exceeded {cfg.max_subscription_pause_days} days",
                customer_notif_title=f"Subscription expired while paused: {sub.plan_title_snapshot}",
                customer_notif_body=(
                    f"Your subscription stayed paused past the {cfg.max_subscription_pause_days}-day limit "
                    "and was cancelled."
                ),
                kitchen_notif_title="Paused subscription auto-cancelled",
                kitchen_notif_body=(
                    f"Subscription '{sub.plan_title_snapshot}' exceeded the "
                    f"{cfg.max_subscription_pause_days}-day pause limit and released capacity."
                ),
            )
            refund_ids.extend(sub_refund_ids)
            notifs.extend(sub_notifs)
            expired_count += 1

        await db.commit()

    if ctx.get("redis"):
        for rid in refund_ids:
            await ctx["redis"].enqueue_job("process_refund", rid)
        for n in notifs:
            if n.push_eligible:
                await ctx["redis"].enqueue_job("deliver_push_notification", str(n.id))
    return expired_count


async def sweep_overdue_timers(ctx, *, outbox_min_age_seconds: int = 15) -> dict[str, int]:
    """
    NFR-004 & Postgres-as-outbox: Periodic safety net for overdue timers, waiting dispatch,
    upcoming meal reminders, slot-windowed auto-dispatch, missed meals, stale paused
    subscriptions, expired idempotency/auth artifacts, and orphaned outbox items.
    """
    now = datetime.now(UTC)
    outbox_cutoff = now - timedelta(seconds=outbox_min_age_seconds)

    async with AsyncSessionLocal() as db:
        overdue_accept_ids = [
            str(oid)
            for oid in (
                await db.execute(
                    select(Order.id).where(
                        Order.status == OrderStatus.WAITING_ACCEPTANCE,
                        Order.acceptance_deadline_at <= now,
                    )
                )
            ).scalars().all()
        ]
        overdue_pay_ids = [
            str(oid)
            for oid in (
                await db.execute(
                    select(Order.id).where(
                        Order.status == OrderStatus.PAYMENT_PENDING,
                        Order.payment_deadline_at.is_not(None),
                        Order.payment_deadline_at <= now,
                    )
                )
            ).scalars().all()
        ]
        overdue_offer_ids = [
            str(oid)
            for oid in (
                await db.execute(
                    select(DeliveryOffer.id).where(
                        DeliveryOffer.status == DeliveryOfferStatus.PENDING,
                        DeliveryOffer.expires_at <= now,
                    )
                )
            ).scalars().all()
        ]
        overdue_sub_ids = [
            str(sid)
            for sid in (
                await db.execute(
                    select(CustomerSubscription.id).where(
                        CustomerSubscription.status == SubscriptionStatus.PENDING_PAYMENT,
                        CustomerSubscription.payment_deadline_at.is_not(None),
                        CustomerSubscription.payment_deadline_at <= now,
                    )
                )
            ).scalars().all()
        ]
        overdue_fulfilment_pay_ids = [
            str(fid)
            for fid in (
                await db.execute(
                    select(SubscriptionFulfilment.id).where(
                        SubscriptionFulfilment.payment_status == PaymentStatus.PENDING,
                        SubscriptionFulfilment.payment_deadline_at.is_not(None),
                        SubscriptionFulfilment.payment_deadline_at <= now,
                    )
                )
            ).scalars().all()
        ]
        stuck_refund_ids = [
            str(rid)
            for rid in (
                await db.execute(
                    select(Refund.id).where(
                        Refund.status == RefundStatus.INITIATED,
                        Refund.created_at <= outbox_cutoff,
                        Refund.attempt_count < MAX_OUTBOX_ATTEMPTS,
                        (Refund.next_retry_at.is_(None) | (Refund.next_retry_at <= now)),
                    )
                )
            ).scalars().all()
        ]
        stuck_push_ids = [
            str(nid)
            for nid in (
                await db.execute(
                    select(Notification.id).where(
                        Notification.push_eligible.is_(True),
                        Notification.delivery_status == NotificationDeliveryStatus.QUEUED,
                        Notification.created_at <= outbox_cutoff,
                        Notification.attempt_count < MAX_OUTBOX_ATTEMPTS,
                        (Notification.next_retry_at.is_(None) | (Notification.next_retry_at <= now)),
                    )
                )
            ).scalars().all()
        ]

    counts = {
        "unaccepted_orders": 0,
        "unpaid_orders": 0,
        "delivery_offers": 0,
        "unpaid_subscriptions": 0,
        "unpaid_fulfilments": 0,
        "waiting_orders_dispatched": 0,
        "upcoming_meal_reminders_sent": 0,
        "auto_dispatched_fulfilments": 0,
        "missed_fulfilments": 0,
        "expired_paused_subscriptions": 0,
        "expired_idempotency_keys_purged": 0,
        "expired_otps_purged": 0,
        "expired_refresh_tokens_purged": 0,
        "stuck_refunds_processed": 0,
        "stuck_pushes_processed": 0,
    }
    for oid in overdue_accept_ids:
        if await expire_unaccepted_order(ctx, oid) == "rejected":
            counts["unaccepted_orders"] += 1
    for oid in overdue_pay_ids:
        if await expire_unpaid_order(ctx, oid) == "expired":
            counts["unpaid_orders"] += 1
    for oid in overdue_offer_ids:
        if await expire_delivery_offer(ctx, oid) == "expired_and_retried":
            counts["delivery_offers"] += 1
    for sid in overdue_sub_ids:
        if await expire_unpaid_subscription(ctx, sid) == "expired":
            counts["unpaid_subscriptions"] += 1
    for fid in overdue_fulfilment_pay_ids:
        if await expire_unpaid_fulfilment(ctx, fid) == "expired":
            counts["unpaid_fulfilments"] += 1

    dispatch_notifs: list[Notification] = []
    dispatch_deferred_jobs: list[DeferredJob] = []
    async with AsyncSessionLocal() as db:
        cfg = await get_or_create_platform_config(db)
        counts["waiting_orders_dispatched"] = await dispatch_waiting_orders(
            db,
            cfg=cfg,
            out_notifications=dispatch_notifs,
            out_deferred_jobs=dispatch_deferred_jobs,
        )
        counts["expired_idempotency_keys_purged"] = await purge_expired_idempotency_keys(
            db,
            now_utc=now,
        )
        auth_purged = await purge_expired_auth_artifacts(db, now_utc=now)
        counts["expired_otps_purged"] = auth_purged["expired_otps_purged"]
        counts["expired_refresh_tokens_purged"] = auth_purged["expired_refresh_tokens_purged"]
        await db.commit()
    await enqueue_deferred_jobs(ctx.get("redis"), dispatch_deferred_jobs)
    if ctx.get("redis"):
        for n in dispatch_notifs:
            if n.push_eligible:
                await ctx["redis"].enqueue_job("deliver_push_notification", str(n.id))

    counts["upcoming_meal_reminders_sent"] = await send_upcoming_meal_reminders(ctx)
    counts["auto_dispatched_fulfilments"] = await auto_dispatch_due_fulfilments(ctx)
    counts["missed_fulfilments"] = await resolve_missed_fulfilments(ctx)
    counts["expired_paused_subscriptions"] = await expire_paused_subscriptions(ctx)

    for rid in stuck_refund_ids:
        if await process_refund(ctx, rid) == "completed":
            counts["stuck_refunds_processed"] += 1
    for nid in stuck_push_ids:
        res = await deliver_push_notification(ctx, nid)
        if res != "noop":
            counts["stuck_pushes_processed"] += 1

    return counts


class WorkerSettings:
    on_startup = worker_startup
    functions = [
        expire_unaccepted_order,
        expire_unpaid_order,
        expire_unpaid_subscription,
        expire_unpaid_fulfilment,
        expire_delivery_offer,
        process_refund,
        deliver_push_notification,
        send_upcoming_meal_reminders,
        auto_dispatch_due_fulfilments,
        resolve_missed_fulfilments,
        expire_paused_subscriptions,
        sweep_overdue_timers,
    ]
    cron_jobs = [
        cron(sweep_overdue_timers, second=0),
    ]
    redis_settings = RedisSettings.from_dsn(settings.redis_url)