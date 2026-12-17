import uuid
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.geo import haversine_km
from app.domain.notifications import create_notification
from app.domain.subscriptions import (
    reconcile_failed_subscription_order,
    remaining_refundable_amount,
    remaining_target_refundable_amount,
)
from app.models import (
    AccountStatus,
    DeliveryAssignment,
    DeliveryOffer,
    DeliveryOfferStatus,
    DeliveryPartnerProfile,
    FulfilmentStatus,
    Kitchen,
    KitchenIncident,
    KitchenIncidentType,
    KitchenPenaltyAction,
    Notification,
    NotificationCategory,
    Order,
    OrderEvent,
    OrderStatus,
    Payment,
    PaymentMethod,
    PaymentStatus,
    PlatformConfig,
    Refund,
    User,
    UserRole,
)

DeferredJob = tuple[str, tuple[str, ...], int]

PRE_PICKUP_STATUSES = (
    OrderStatus.WAITING_ACCEPTANCE,
    OrderStatus.PAYMENT_PENDING,
    OrderStatus.PAYMENT_CONFIRMED,
    OrderStatus.PREPARING,
)

IN_TRANSIT_STATUSES = (
    OrderStatus.READY_FOR_PICKUP,
    OrderStatus.PARTNER_ASSIGNED,
    OrderStatus.PICKED_UP,
)


async def enqueue_deferred_jobs(arq_pool, jobs: list[DeferredJob]) -> None:
    """Call AFTER db.commit() to avoid enqueuing timers for uncommitted transactions."""
    if arq_pool is None:
        return
    for func_name, args, delay_seconds in jobs:
        await arq_pool.enqueue_job(func_name, *args, _defer_by=timedelta(seconds=delay_seconds))


def _incident_cutoff(kitchen: Kitchen, cfg: PlatformConfig, now: datetime) -> datetime:
    window_start = now - timedelta(days=cfg.incident_window_days)
    if kitchen.penalty_reset_at is not None and kitchen.penalty_reset_at > window_start:
        return kitchen.penalty_reset_at
    return window_start


async def cancel_inflight_orders_on_kitchen_suspension(
    db: AsyncSession,
    *,
    kitchen_id: uuid.UUID,
    reason: str,
    actor: User | None = None,
    exclude_order_id: uuid.UUID | None = None,
    out_notifications: list[Notification] | None = None,
    out_refund_ids: list[str] | None = None,
) -> tuple[list[str], list[str]]:
    """
    Bug 6: When a kitchen is suspended (manually, via owner suspension, or via reliability penalty),
    auto-cancel and auto-refund all pre-pickup in-flight orders. Already-packed / in-transit orders
    are left intact and surfaced to admins for explicit operational handling.
    """
    pre_stmt = (
        select(Order)
        .where(
            Order.kitchen_id == kitchen_id,
            Order.status.in_(PRE_PICKUP_STATUSES),
        )
        .with_for_update()
    )
    if exclude_order_id is not None:
        pre_stmt = pre_stmt.where(Order.id != exclude_order_id)

    pre_orders = (await db.execute(pre_stmt)).scalars().all()
    cancelled_order_ids: list[str] = []

    for order in pre_orders:
        prior_status = order.status
        order.status = OrderStatus.CANCELLED
        order.failure_reason = f"Kitchen suspended: {reason}"

        pending_payments = (
            await db.execute(
                select(Payment).where(
                    Payment.order_id == order.id,
                    Payment.status == PaymentStatus.PENDING,
                )
            )
        ).scalars().all()
        for p in pending_payments:
            p.status = PaymentStatus.EXPIRED

        refund_id: str | None = None
        is_sub_order, sub_refund_id = await reconcile_failed_subscription_order(
            db,
            order=order,
            target_status=FulfilmentStatus.CANCELLED,
            reason=f"Auto-refund — kitchen suspended: {reason}",
            issue_refund=True,
        )
        if is_sub_order:
            refund_id = sub_refund_id
        elif order.payment_method == PaymentMethod.UPI and order.payment_status == PaymentStatus.PAID:
            paid_payment = (
                await db.execute(
                    select(Payment).where(
                        Payment.order_id == order.id,
                        Payment.status == PaymentStatus.PAID,
                        Payment.method == PaymentMethod.UPI,
                    )
                )
            ).scalars().first()
            if paid_payment is not None:
                pay_rem = await remaining_refundable_amount(db, paid_payment)
                target_rem = await remaining_target_refundable_amount(
                    db, max_amount=order.total_amount, order_id=order.id
                )
                amt = min(order.total_amount, pay_rem, target_rem)
                if amt > Decimal("0.00"):
                    refund = Refund(
                        order_id=order.id,
                        payment_id=paid_payment.id,
                        amount=amt,
                        reason=f"Auto-refund — kitchen suspended: {reason}",
                    )
                    db.add(refund)
                    await db.flush()
                    refund_id = str(refund.id)

        if refund_id is not None and out_refund_ids is not None:
            out_refund_ids.append(refund_id)

        db.add(
            OrderEvent(
                order_id=order.id,
                status=OrderStatus.CANCELLED,
                actor_id=actor.id if actor else None,
                actor_role=actor.role.value if actor else "system",
                note=(
                    f"Auto-cancelled from '{prior_status.value}' due to kitchen suspension: {reason}"
                    + (" (full refund initiated)" if refund_id else "")
                ),
            )
        )
        notif = await create_notification(
            db,
            user_id=order.customer_id,
            category=NotificationCategory.ORDER,
            title=f"Order {order.order_code} cancelled",
            body=(
                "This kitchen was temporarily suspended before your order could be dispatched."
                + (" Full refund initiated." if refund_id else "")
            ),
            entity_type="order",
            entity_id=str(order.id),
            is_transactional=True,
        )
        if out_notifications is not None:
            out_notifications.append(notif)
        cancelled_order_ids.append(str(order.id))

    transit_stmt = select(Order.id).where(
        Order.kitchen_id == kitchen_id,
        Order.status.in_(IN_TRANSIT_STATUSES),
    )
    if exclude_order_id is not None:
        transit_stmt = transit_stmt.where(Order.id != exclude_order_id)

    active_delivery_order_ids = [str(oid) for oid in (await db.execute(transit_stmt)).scalars().all()]

    if active_delivery_order_ids:
        admin_ids = (
            await db.execute(
                select(User.id).where(User.role == UserRole.ADMIN, User.status == AccountStatus.ACTIVE)
            )
        ).scalars().all()
        for admin_id in admin_ids:
            alert = await create_notification(
                db,
                user_id=admin_id,
                category=NotificationCategory.KITCHEN,
                title="Suspended kitchen has in-transit orders",
                body=(
                    f"{len(active_delivery_order_ids)} order(s) were already ready/in-transit when "
                    f"kitchen {kitchen_id} was suspended and require ops review."
                ),
                entity_type="kitchen_suspension_transit",
                entity_id=str(kitchen_id),
                is_transactional=True,
            )
            if out_notifications is not None:
                out_notifications.append(alert)

    return cancelled_order_ids, active_delivery_order_ids


async def record_kitchen_incident(
    db: AsyncSession,
    *,
    kitchen_id: uuid.UUID,
    order_id: uuid.UUID,
    incident_type: KitchenIncidentType,
    cfg: PlatformConfig,
    out_notifications: list[Notification] | None = None,
    out_refund_ids: list[str] | None = None,
) -> KitchenIncident:
    """FR-097 & BR-029: Rolling-window reliability tracking; resets on admin reinstatement."""
    now = datetime.now(UTC)
    kitchen = (await db.execute(select(Kitchen).where(Kitchen.id == kitchen_id).with_for_update())).scalar_one()
    cutoff = _incident_cutoff(kitchen, cfg, now)

    prior_count = (
        await db.execute(
            select(func.count(KitchenIncident.id)).where(
                KitchenIncident.kitchen_id == kitchen_id,
                KitchenIncident.created_at >= cutoff,
            )
        )
    ).scalar_one()
    total_incidents = prior_count + 1

    if total_incidents <= cfg.kitchen_incident_warn_limit:
        action = KitchenPenaltyAction.WARNING
        note = f"Warning issued (incident #{total_incidents} in window: {incident_type.value})"
    elif total_incidents < cfg.kitchen_incident_suspend_limit:
        action = KitchenPenaltyAction.REDUCED_VISIBILITY
        note = f"Search visibility reduced (incident #{total_incidents} in window: {incident_type.value})"
    else:
        action = KitchenPenaltyAction.SUSPENDED
        kitchen.is_active = False
        kitchen.is_open = False
        note = f"Kitchen auto-suspended after {total_incidents} reliability incidents in window"
        await cancel_inflight_orders_on_kitchen_suspension(
            db,
            kitchen_id=kitchen_id,
            reason=note,
            actor=None,
            exclude_order_id=order_id,
            out_notifications=out_notifications,
            out_refund_ids=out_refund_ids,
        )

    incident = KitchenIncident(
        kitchen_id=kitchen_id,
        order_id=order_id,
        incident_type=incident_type,
        action_taken=action,
        note=note,
    )
    db.add(incident)
    return incident


async def get_penalized_kitchen_ids(
    db: AsyncSession,
    kitchens: list[Kitchen],
    cfg: PlatformConfig,
) -> set[uuid.UUID]:
    """Return kitchens currently under an active rolling-window REDUCED_VISIBILITY penalty."""
    if not kitchens:
        return set()
    now = datetime.now(UTC)
    window_start = now - timedelta(days=cfg.incident_window_days)
    cutoffs = {k.id: _incident_cutoff(k, cfg, now) for k in kitchens}

    rows = (
        await db.execute(
            select(KitchenIncident.kitchen_id, KitchenIncident.created_at).where(
                KitchenIncident.kitchen_id.in_(list(cutoffs.keys())),
                KitchenIncident.action_taken == KitchenPenaltyAction.REDUCED_VISIBILITY,
                KitchenIncident.created_at >= window_start,
            )
        )
    ).all()
    return {kid for kid, created_at in rows if created_at >= cutoffs[kid]}


async def _notify_admins_escalation(
    db: AsyncSession,
    *,
    order: Order,
    reason: str,
    out_notifications: list[Notification] | None = None,
) -> None:
    """FR-060: Alert active admins once per order when auto-dispatch needs manual intervention."""
    already_sent = (
        await db.execute(
            select(Notification.id).where(
                Notification.entity_type == "delivery_escalation",
                Notification.entity_id == str(order.id),
            )
        )
    ).scalars().first()
    if already_sent:
        return

    admin_ids = (
        await db.execute(
            select(User.id).where(User.role == UserRole.ADMIN, User.status == AccountStatus.ACTIVE)
        )
    ).scalars().all()
    for admin_id in admin_ids:
        notif = await create_notification(
            db,
            user_id=admin_id,
            category=NotificationCategory.DELIVERY,
            title=f"Delivery escalation: {order.order_code}",
            body=reason,
            entity_type="delivery_escalation",
            entity_id=str(order.id),
            is_transactional=True,
        )
        if out_notifications is not None:
            out_notifications.append(notif)


async def dispatch_next_delivery_offer(
    db: AsyncSession,
    *,
    order: Order,
    cfg: PlatformConfig,
    log_escalation: bool = True,
    out_notifications: list[Notification] | None = None,
    out_deferred_jobs: list[DeferredJob] | None = None,
) -> DeliveryOffer | None:
    """FR-058, FR-060, FR-091: Offer to nearest eligible partner; retry expired partners up to limit; alert admins on stall."""
    if order.status != OrderStatus.READY_FOR_PICKUP:
        return None

    now = datetime.now(UTC)
    existing_pending = (
        await db.execute(
            select(DeliveryOffer).where(
                DeliveryOffer.order_id == order.id,
                DeliveryOffer.status == DeliveryOfferStatus.PENDING,
                DeliveryOffer.expires_at > now,
            )
        )
    ).scalars().first()
    if existing_pending:
        return existing_pending

    kitchen = (await db.execute(select(Kitchen).where(Kitchen.id == order.kitchen_id))).scalar_one()

    prior_offers = (
        await db.execute(select(DeliveryOffer).where(DeliveryOffer.order_id == order.id))
    ).scalars().all()
    failed_attempts = sum(
        1 for o in prior_offers if o.status in (DeliveryOfferStatus.REJECTED, DeliveryOfferStatus.EXPIRED)
    )
    attempt_num = len(prior_offers) + 1

    # Accepted offers from partners later suspended do not penalize the auto-dispatch retry budget
    if failed_attempts >= cfg.max_delivery_offer_attempts:
        msg = (
            f"Auto-dispatch reached max {cfg.max_delivery_offer_attempts} attempts for {order.order_code} "
            "— requires manual admin assignment"
        )
        if log_escalation:
            db.add(OrderEvent(order_id=order.id, status=OrderStatus.READY_FOR_PICKUP, actor_role="system", note=msg))
        await _notify_admins_escalation(db, order=order, reason=msg, out_notifications=out_notifications)
        return None

    tried_partner_ids = {o.partner_id for o in prior_offers}
    rejected_partner_ids = {o.partner_id for o in prior_offers if o.status == DeliveryOfferStatus.REJECTED}

    busy_partner_ids = set(
        (
            await db.execute(
                select(DeliveryAssignment.partner_id).where(
                    DeliveryAssignment.delivered_at.is_(None),
                    DeliveryAssignment.failed_at.is_(None),
                )
            )
        ).scalars().all()
    )

    candidates = (
        await db.execute(
            select(DeliveryPartnerProfile, User)
            .join(User, DeliveryPartnerProfile.user_id == User.id)
            .where(
                DeliveryPartnerProfile.is_online.is_(True),
                User.status == AccountStatus.ACTIVE,
            )
        )
    ).all()

    fresh_eligible: list[tuple[float, DeliveryPartnerProfile]] = []
    retry_eligible: list[tuple[float, DeliveryPartnerProfile]] = []

    for profile, _user in candidates:
        if profile.user_id in busy_partner_ids or profile.user_id in rejected_partner_ids:
            continue
        dist = haversine_km(
            float(profile.current_lat),
            float(profile.current_lng),
            float(kitchen.latitude),
            float(kitchen.longitude),
        )
        if profile.user_id not in tried_partner_ids:
            fresh_eligible.append((dist, profile))
        else:
            # Partner's prior offer expired rather than being explicitly rejected — eligible for retry round
            retry_eligible.append((dist, profile))

    eligible = fresh_eligible or retry_eligible
    if not eligible:
        msg = f"No eligible online delivery partner available for {order.order_code} — queued for retry / admin intervention"
        if log_escalation:
            db.add(OrderEvent(order_id=order.id, status=OrderStatus.READY_FOR_PICKUP, actor_role="system", note=msg))
        await _notify_admins_escalation(db, order=order, reason=msg, out_notifications=out_notifications)
        return None

    eligible.sort(key=lambda pair: pair[0])
    nearest_dist, chosen_profile = eligible[0]
    dist_dec = Decimal(str(nearest_dist)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    payout = (cfg.delivery_base_payout + (order.distance_km * cfg.delivery_per_km_payout)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )

    offer = DeliveryOffer(
        order_id=order.id,
        partner_id=chosen_profile.user_id,
        attempt_number=attempt_num,
        distance_to_kitchen_km=dist_dec,
        payout_amount=payout,
        status=DeliveryOfferStatus.PENDING,
        expires_at=now + timedelta(seconds=cfg.delivery_offer_seconds),
    )
    db.add(offer)
    await db.flush()

    db.add(
        OrderEvent(
            order_id=order.id,
            status=OrderStatus.READY_FOR_PICKUP,
            actor_role="system",
            note=f"Delivery offer #{attempt_num} sent to nearest partner ({dist_dec} km from kitchen)",
        )
    )

    partner_notif = await create_notification(
        db,
        user_id=chosen_profile.user_id,
        category=NotificationCategory.DELIVERY,
        title=f"New delivery offer: {order.order_code}",
        body=f"Pickup at {kitchen.name} ({kitchen.area}). Payout ₹{payout}. Respond within {cfg.delivery_offer_seconds}s.",
        entity_type="delivery_offer",
        entity_id=str(offer.id),
        is_transactional=True,
    )
    if out_notifications is not None:
        out_notifications.append(partner_notif)

    if out_deferred_jobs is not None:
        out_deferred_jobs.append(("expire_delivery_offer", (str(offer.id),), cfg.delivery_offer_seconds))

    return offer


async def dispatch_waiting_orders(
    db: AsyncSession,
    *,
    cfg: PlatformConfig,
    limit: int = 20,
    out_notifications: list[Notification] | None = None,
    out_deferred_jobs: list[DeferredJob] | None = None,
) -> int:
    """Retry dispatch for READY_FOR_PICKUP orders that currently have no active pending offer."""
    now = datetime.now(UTC)
    orders_with_pending_offer = select(DeliveryOffer.order_id).where(
        DeliveryOffer.status == DeliveryOfferStatus.PENDING,
        DeliveryOffer.expires_at > now,
    )
    waiting_ids = (
        await db.execute(
            select(Order.id)
            .where(
                Order.status == OrderStatus.READY_FOR_PICKUP,
                Order.id.notin_(orders_with_pending_offer),
            )
            .order_by(Order.updated_at.asc())
            .limit(limit)
        )
    ).scalars().all()

    dispatched = 0
    for oid in waiting_ids:
        order = (
            await db.execute(select(Order).where(Order.id == oid).with_for_update(skip_locked=True))
        ).scalar_one_or_none()
        if not order or order.status != OrderStatus.READY_FOR_PICKUP:
            continue
        offer = await dispatch_next_delivery_offer(
            db,
            order=order,
            cfg=cfg,
            log_escalation=False,
            out_notifications=out_notifications,
            out_deferred_jobs=out_deferred_jobs,
        )
        if offer is not None:
            dispatched += 1
    return dispatched