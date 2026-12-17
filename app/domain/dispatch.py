import uuid
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.geo import haversine_km
from app.domain.notifications import create_notification
from app.models import (
    AccountStatus,
    DeliveryAssignment,
    DeliveryOffer,
    DeliveryOfferStatus,
    DeliveryPartnerProfile,
    Kitchen,
    KitchenIncident,
    KitchenIncidentType,
    KitchenPenaltyAction,
    Notification,
    NotificationCategory,
    Order,
    OrderEvent,
    OrderStatus,
    PlatformConfig,
    User,
    UserRole,
)

DeferredJob = tuple[str, tuple[str, ...], int]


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


async def record_kitchen_incident(
    db: AsyncSession,
    *,
    kitchen_id: uuid.UUID,
    order_id: uuid.UUID,
    incident_type: KitchenIncidentType,
    cfg: PlatformConfig,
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
    """Bug 6 & FR-060: Alert active admins once per order when auto-dispatch needs manual intervention."""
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