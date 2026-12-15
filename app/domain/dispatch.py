from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.customer import haversine_km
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
    Order,
    OrderEvent,
    OrderStatus,
    PlatformConfig,
    User,
)


async def record_kitchen_incident(
    db: AsyncSession,
    *,
    kitchen_id: uuid.UUID,
    order_id: uuid.UUID,
    incident_type: KitchenIncidentType,
    cfg: PlatformConfig,
) -> KitchenIncident:
    """FR-097 & BR-029: First incident warns; repeated incidents escalate gradually."""
    prior_count = (
        await db.execute(select(func.count(KitchenIncident.id)).where(KitchenIncident.kitchen_id == kitchen_id))
    ).scalar_one()
    total_incidents = prior_count + 1

    kitchen = (await db.execute(select(Kitchen).where(Kitchen.id == kitchen_id))).scalar_one()

    if total_incidents <= cfg.kitchen_incident_warn_limit:
        action = KitchenPenaltyAction.WARNING
        note = f"Warning issued (incident #{total_incidents}: {incident_type.value})"
    elif total_incidents < cfg.kitchen_incident_suspend_limit:
        action = KitchenPenaltyAction.REDUCED_VISIBILITY
        note = f"Search visibility reduced (incident #{total_incidents}: {incident_type.value})"
    else:
        action = KitchenPenaltyAction.SUSPENDED
        kitchen.is_active = False
        kitchen.is_open = False
        note = f"Kitchen auto-suspended after {total_incidents} reliability incidents"

    incident = KitchenIncident(
        kitchen_id=kitchen_id,
        order_id=order_id,
        incident_type=incident_type,
        action_taken=action,
        note=note,
    )
    db.add(incident)
    return incident


async def dispatch_next_delivery_offer(
    db: AsyncSession,
    *,
    order: Order,
    cfg: PlatformConfig,
    arq_pool=None,
) -> DeliveryOffer | None:
    """FR-058 & FR-060: Offer assignment to nearest eligible online partner, excluding prior attempts."""
    if order.status != OrderStatus.READY_FOR_PICKUP:
        return None

    kitchen = (await db.execute(select(Kitchen).where(Kitchen.id == order.kitchen_id))).scalar_one()

    prior_offers = (
        await db.execute(select(DeliveryOffer).where(DeliveryOffer.order_id == order.id))
    ).scalars().all()
    tried_partner_ids = {o.partner_id for o in prior_offers}
    attempt_num = len(prior_offers) + 1

    # Exclude partners currently on an active delivery
    busy_partner_ids = (
        await db.execute(
            select(DeliveryAssignment.partner_id).where(
                DeliveryAssignment.delivered_at.is_(None),
                DeliveryAssignment.failed_at.is_(None),
            )
        )
    ).scalars().all()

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

    eligible: list[tuple[float, DeliveryPartnerProfile]] = []
    for profile, _user in candidates:
        if profile.user_id in tried_partner_ids or profile.user_id in set(busy_partner_ids):
            continue
        dist = haversine_km(
            float(profile.current_lat),
            float(profile.current_lng),
            float(kitchen.latitude),
            float(kitchen.longitude),
        )
        eligible.append((dist, profile))

    if not eligible:
        db.add(
            OrderEvent(
                order_id=order.id,
                status=OrderStatus.READY_FOR_PICKUP,
                actor_role="system",
                note="No eligible online delivery partner available — escalated for admin intervention",
            )
        )
        return None

    eligible.sort(key=lambda pair: pair[0])
    nearest_dist, chosen_profile = eligible[0]
    dist_dec = Decimal(str(nearest_dist)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    payout = (Decimal("35.00") + (order.distance_km * Decimal("8.00"))).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    now = datetime.now(timezone.utc)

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

    if arq_pool is not None:
        await arq_pool.enqueue_job(
            "expire_delivery_offer",
            str(offer.id),
            _defer_by=timedelta(seconds=cfg.delivery_offer_seconds),
        )

    return offer