import uuid
from datetime import UTC, datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.database import get_db
from app.core.security import require_roles
from app.domain.config import get_or_create_platform_config
from app.domain.dispatch import (
    DeferredJob,
    dispatch_next_delivery_offer,
    dispatch_waiting_orders,
    enqueue_deferred_jobs,
)
from app.domain.ledger import credit_order_delivery, credit_subscription_meal_earned
from app.domain.notifications import create_notification, enqueue_push_deliveries
from app.domain.subscriptions import maybe_complete_subscription
from app.models import (
    CustomerSubscription,
    DeliveryAssignment,
    DeliveryOffer,
    DeliveryOfferStatus,
    DeliveryPartnerProfile,
    FulfilmentStatus,
    Kitchen,
    Notification,
    NotificationCategory,
    Order,
    OrderEvent,
    OrderStatus,
    Payment,
    PaymentMethod,
    PaymentStatus,
    SubscriptionFulfilment,
    SubscriptionPaymentOption,
    User,
    UserRole,
)
from app.schemas.bridges import ActiveDeliveryOut, DeliveryPartnerMeOut
from app.schemas.slice3 import DeliveryFailureReport, DeliveryOfferOut, PartnerAvailabilityUpdate

router = APIRouter(prefix="/delivery", tags=["delivery"])


@router.patch("/availability")
async def set_availability(
    body: PartnerAvailabilityUpdate,
    request: Request,
    partner: User = Depends(require_roles(UserRole.DELIVERY)),
    db: AsyncSession = Depends(get_db),
):
    profile = (
        await db.execute(select(DeliveryPartnerProfile).where(DeliveryPartnerProfile.user_id == partner.id))
    ).scalar_one_or_none()
    if not profile:
        raise HTTPException(status_code=404, detail="Delivery partner profile not found")

    profile.is_online = body.is_online
    if body.current_lat is not None:
        profile.current_lat = body.current_lat
    if body.current_lng is not None:
        profile.current_lng = body.current_lng
    await db.flush()

    dispatched = 0
    notifs: list[Notification] = []
    deferred_jobs: list[DeferredJob] = []
    if profile.is_online:
        cfg = await get_or_create_platform_config(db)
        dispatched = await dispatch_waiting_orders(
            db,
            cfg=cfg,
            out_notifications=notifs,
            out_deferred_jobs=deferred_jobs,
        )

    await db.commit()
    await enqueue_deferred_jobs(request.app.state.arq, deferred_jobs)
    await enqueue_push_deliveries(request.app.state.arq, notifs)
    return {"is_online": profile.is_online, "dispatched_orders": dispatched}


@router.get("/offers", response_model=list[DeliveryOfferOut])
async def list_pending_offers(
    partner: User = Depends(require_roles(UserRole.DELIVERY)),
    db: AsyncSession = Depends(get_db),
):
    now = datetime.now(UTC)
    rows = (
        await db.execute(
            select(DeliveryOffer, Order, Kitchen)
            .join(Order, DeliveryOffer.order_id == Order.id)
            .join(Kitchen, Order.kitchen_id == Kitchen.id)
            .where(
                DeliveryOffer.partner_id == partner.id,
                DeliveryOffer.status == DeliveryOfferStatus.PENDING,
                DeliveryOffer.expires_at > now,
            )
        )
    ).all()

    out: list[DeliveryOfferOut] = []
    for offer, order, kitchen in rows:
        cod_due = order.total_amount if order.payment_method == PaymentMethod.COD else Decimal("0.00")
        out.append(
            DeliveryOfferOut(
                id=offer.id,
                order_id=order.id,
                order_code=order.order_code,
                kitchen_name=kitchen.name,
                kitchen_area=kitchen.area,
                delivery_area=order.delivery_address_snapshot.get("area", ""),
                distance_to_kitchen_km=offer.distance_to_kitchen_km,
                payout_amount=offer.payout_amount,
                cod_amount_to_collect=cod_due,
                status=offer.status,
                expires_at=offer.expires_at,
            )
        )
    return out


@router.post("/offers/{offer_id}/accept")
async def accept_offer(
    offer_id: uuid.UUID,
    request: Request,
    partner: User = Depends(require_roles(UserRole.DELIVERY)),
    db: AsyncSession = Depends(get_db),
):
    now = datetime.now(UTC)
    offer = (
        await db.execute(
            select(DeliveryOffer)
            .where(DeliveryOffer.id == offer_id, DeliveryOffer.partner_id == partner.id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if not offer or offer.status != DeliveryOfferStatus.PENDING:
        raise HTTPException(status_code=409, detail="Offer is no longer available")
    if now > offer.expires_at:
        offer.status = DeliveryOfferStatus.EXPIRED
        await db.commit()
        raise HTTPException(status_code=409, detail="Offer has expired")

    active = (
        await db.execute(
            select(DeliveryAssignment).where(
                DeliveryAssignment.partner_id == partner.id,
                DeliveryAssignment.delivered_at.is_(None),
                DeliveryAssignment.failed_at.is_(None),
            )
        )
    ).scalars().first()
    if active:
        raise HTTPException(status_code=409, detail="Complete your current active delivery first")

    order = (await db.execute(select(Order).where(Order.id == offer.order_id).with_for_update())).scalar_one()
    if order.status != OrderStatus.READY_FOR_PICKUP:
        raise HTTPException(status_code=409, detail="Order is no longer awaiting pickup assignment")

    offer.status = DeliveryOfferStatus.ACCEPTED
    offer.responded_at = now
    order.status = OrderStatus.PARTNER_ASSIGNED

    assignment = DeliveryAssignment(
        order_id=order.id,
        partner_id=partner.id,
        assigned_at=now,
    )
    db.add(assignment)
    db.add(
        OrderEvent(
            order_id=order.id,
            status=OrderStatus.PARTNER_ASSIGNED,
            actor_id=partner.id,
            actor_role=partner.role.value,
            note=f"Delivery partner {partner.full_name} accepted assignment",
        )
    )
    notif = await create_notification(
        db,
        user_id=order.customer_id,
        category=NotificationCategory.DELIVERY,
        title=f"Partner assigned for {order.order_code}",
        body=f"{partner.full_name} is heading to the kitchen to pick up your meal.",
        entity_type="order",
        entity_id=str(order.id),
        is_transactional=True,
    )
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Complete your current active delivery first or offer already assigned",
        ) from exc

    await enqueue_push_deliveries(request.app.state.arq, [notif])
    return {"assignment_id": str(assignment.id), "order_id": str(order.id), "status": order.status.value}


@router.post("/offers/{offer_id}/reject")
async def reject_offer(
    offer_id: uuid.UUID,
    request: Request,
    partner: User = Depends(require_roles(UserRole.DELIVERY)),
    db: AsyncSession = Depends(get_db),
):
    offer = (
        await db.execute(
            select(DeliveryOffer)
            .where(DeliveryOffer.id == offer_id, DeliveryOffer.partner_id == partner.id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if not offer or offer.status != DeliveryOfferStatus.PENDING:
        raise HTTPException(status_code=409, detail="Offer is no longer pending")

    offer.status = DeliveryOfferStatus.REJECTED
    offer.responded_at = datetime.now(UTC)

    order = (await db.execute(select(Order).where(Order.id == offer.order_id).with_for_update())).scalar_one()
    cfg = await get_or_create_platform_config(db)

    notifs: list[Notification] = []
    deferred_jobs: list[DeferredJob] = []
    await dispatch_next_delivery_offer(
        db,
        order=order,
        cfg=cfg,
        out_notifications=notifs,
        out_deferred_jobs=deferred_jobs,
    )
    await db.commit()
    await enqueue_deferred_jobs(request.app.state.arq, deferred_jobs)
    await enqueue_push_deliveries(request.app.state.arq, notifs)
    return {"status": "rejected_and_requeued"}


@router.post("/orders/{order_id}/pickup")
async def mark_picked_up(
    order_id: uuid.UUID,
    request: Request,
    partner: User = Depends(require_roles(UserRole.DELIVERY)),
    db: AsyncSession = Depends(get_db),
):
    assignment = (
        await db.execute(
            select(DeliveryAssignment)
            .where(
                DeliveryAssignment.order_id == order_id,
                DeliveryAssignment.partner_id == partner.id,
                DeliveryAssignment.failed_at.is_(None),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if not assignment:
        raise HTTPException(status_code=403, detail="You are not assigned to this order")

    order = (await db.execute(select(Order).where(Order.id == order_id).with_for_update())).scalar_one()
    if order.status != OrderStatus.PARTNER_ASSIGNED:
        raise HTTPException(status_code=409, detail=f"Cannot pick up order in state '{order.status}'")

    now = datetime.now(UTC)
    assignment.picked_up_at = now
    order.status = OrderStatus.PICKED_UP
    db.add(
        OrderEvent(
            order_id=order.id,
            status=OrderStatus.PICKED_UP,
            actor_id=partner.id,
            actor_role=partner.role.value,
            note=f"Picked up from kitchen by {partner.full_name}",
        )
    )
    notif = await create_notification(
        db,
        user_id=order.customer_id,
        category=NotificationCategory.DELIVERY,
        title=f"Order {order.order_code} picked up",
        body=f"{partner.full_name} has picked up your meal and is on the way.",
        entity_type="order",
        entity_id=str(order.id),
        is_transactional=True,
    )
    await db.commit()
    await enqueue_push_deliveries(request.app.state.arq, [notif])
    return {"order_id": str(order.id), "status": order.status.value}


@router.post("/orders/{order_id}/complete")
async def mark_delivered(
    order_id: uuid.UUID,
    request: Request,
    partner: User = Depends(require_roles(UserRole.DELIVERY)),
    db: AsyncSession = Depends(get_db),
):
    assignment = (
        await db.execute(
            select(DeliveryAssignment)
            .where(
                DeliveryAssignment.order_id == order_id,
                DeliveryAssignment.partner_id == partner.id,
                DeliveryAssignment.failed_at.is_(None),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if not assignment:
        raise HTTPException(status_code=403, detail="You are not assigned to this order")

    order = (await db.execute(select(Order).where(Order.id == order_id).with_for_update())).scalar_one()
    if order.status != OrderStatus.PICKED_UP:
        raise HTTPException(status_code=409, detail="Order must be picked up before marking delivered")

    now = datetime.now(UTC)
    assignment.delivered_at = now
    if order.payment_method == PaymentMethod.COD:
        assignment.cod_collected = True
        order.payment_status = PaymentStatus.PAID

    order.status = OrderStatus.DELIVERED
    profile = (
        await db.execute(select(DeliveryPartnerProfile).where(DeliveryPartnerProfile.user_id == partner.id))
    ).scalar_one()
    profile.completed_deliveries += 1

    db.add(
        OrderEvent(
            order_id=order.id,
            status=OrderStatus.DELIVERED,
            actor_id=partner.id,
            actor_role=partner.role.value,
            note="Delivered to customer",
        )
    )

    # Consistent lock order: CustomerSubscription -> SubscriptionFulfilment
    link = (
        await db.execute(
            select(SubscriptionFulfilment.id, SubscriptionFulfilment.subscription_id).where(
                SubscriptionFulfilment.order_id == order.id
            )
        )
    ).first()

    if link is not None:
        fid, sid = link
        sub = (
            await db.execute(
                select(CustomerSubscription)
                .where(CustomerSubscription.id == sid)
                .options(selectinload(CustomerSubscription.fulfilments))
                .with_for_update()
            )
        ).scalar_one()
        linked_fulfilment = (
            await db.execute(
                select(SubscriptionFulfilment)
                .where(SubscriptionFulfilment.id == fid)
                .with_for_update()
            )
        ).scalar_one()

        linked_fulfilment.status = FulfilmentStatus.DELIVERED
        for f in sub.fulfilments:
            if f.id == linked_fulfilment.id:
                f.status = FulfilmentStatus.DELIVERED

        if sub.payment_option == SubscriptionPaymentOption.PER_MEAL and order.payment_method == PaymentMethod.COD:
            linked_fulfilment.payment_status = PaymentStatus.PAID
            cod_pay = (
                await db.execute(
                    select(Payment).where(
                        Payment.fulfilment_id == linked_fulfilment.id,
                        Payment.method == PaymentMethod.COD,
                    )
                )
            ).scalars().first()
            if cod_pay:
                cod_pay.status = PaymentStatus.PAID
                cod_pay.verified_at = now

        # Earned-on-delivery credit for BOTH full_plan (1/N) and per_meal (idempotent)
        await credit_subscription_meal_earned(
            db,
            sub=sub,
            fulfilment=linked_fulfilment,
            order=order,
        )
        maybe_complete_subscription(sub)
    else:
        await credit_order_delivery(db, order=order)

    notif = await create_notification(
        db,
        user_id=order.customer_id,
        category=NotificationCategory.DELIVERY,
        title=f"Order {order.order_code} delivered",
        body="Your meal has been delivered. Enjoy your meal!",
        entity_type="order",
        entity_id=str(order.id),
        is_transactional=True,
    )
    await db.flush()

    notifs: list[Notification] = [notif]
    deferred_jobs: list[DeferredJob] = []
    if profile.is_online:
        cfg = await get_or_create_platform_config(db)
        await dispatch_waiting_orders(
            db,
            cfg=cfg,
            out_notifications=notifs,
            out_deferred_jobs=deferred_jobs,
        )

    await db.commit()
    await enqueue_deferred_jobs(request.app.state.arq, deferred_jobs)
    await enqueue_push_deliveries(request.app.state.arq, notifs)
    return {"order_id": str(order.id), "status": order.status.value}


@router.post("/orders/{order_id}/undeliverable")
async def report_undeliverable(
    order_id: uuid.UUID,
    body: DeliveryFailureReport,
    request: Request,
    partner: User = Depends(require_roles(UserRole.DELIVERY)),
    db: AsyncSession = Depends(get_db),
):
    """FR-064: Partner reports delivery cannot be completed; escalates for attribution & refund."""
    assignment = (
        await db.execute(
            select(DeliveryAssignment)
            .where(
                DeliveryAssignment.order_id == order_id,
                DeliveryAssignment.partner_id == partner.id,
                DeliveryAssignment.failed_at.is_(None),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if not assignment:
        raise HTTPException(status_code=403, detail="You are not assigned to this order")

    order = (await db.execute(select(Order).where(Order.id == order_id).with_for_update())).scalar_one()
    if order.status not in (OrderStatus.PARTNER_ASSIGNED, OrderStatus.PICKED_UP):
        raise HTTPException(status_code=409, detail="Order is not in an active delivery state")

    now = datetime.now(UTC)
    assignment.failed_at = now
    assignment.failure_reason = body.reason
    order.status = OrderStatus.UNDELIVERABLE
    order.failure_reason = body.reason

    db.add(
        OrderEvent(
            order_id=order.id,
            status=OrderStatus.UNDELIVERABLE,
            actor_id=partner.id,
            actor_role=partner.role.value,
            note=f"Delivery reported undeliverable: {body.reason} (awaiting support/admin fault attribution)",
        )
    )
    notif = await create_notification(
        db,
        user_id=order.customer_id,
        category=NotificationCategory.DELIVERY,
        title=f"Delivery issue on {order.order_code}",
        body=f"Order marked undeliverable: {body.reason}. Support will review and update you.",
        entity_type="order",
        entity_id=str(order.id),
        is_transactional=True,
    )
    await db.flush()

    notifs: list[Notification] = [notif]
    deferred_jobs: list[DeferredJob] = []
    profile = (
        await db.execute(select(DeliveryPartnerProfile).where(DeliveryPartnerProfile.user_id == partner.id))
    ).scalar_one_or_none()
    if profile and profile.is_online:
        cfg = await get_or_create_platform_config(db)
        await dispatch_waiting_orders(
            db,
            cfg=cfg,
            out_notifications=notifs,
            out_deferred_jobs=deferred_jobs,
        )

    await db.commit()
    await enqueue_deferred_jobs(request.app.state.arq, deferred_jobs)
    await enqueue_push_deliveries(request.app.state.arq, notifs)
    return {"order_id": str(order.id), "status": order.status.value}


@router.get("/me", response_model=DeliveryPartnerMeOut)
async def get_partner_profile(
    partner: User = Depends(require_roles(UserRole.DELIVERY)),
    db: AsyncSession = Depends(get_db),
):
    profile = (
        await db.execute(select(DeliveryPartnerProfile).where(DeliveryPartnerProfile.user_id == partner.id))
    ).scalar_one_or_none()
    if not profile:
        raise HTTPException(status_code=404, detail="Delivery partner profile not found")

    return DeliveryPartnerMeOut(
        user_id=partner.id,
        full_name=partner.full_name,
        phone=partner.phone,
        vehicle_type=profile.vehicle_type,
        vehicle_number=profile.vehicle_number,
        is_online=profile.is_online,
        current_lat=profile.current_lat,
        current_lng=profile.current_lng,
        rating_avg=profile.rating_avg,
        completed_deliveries=profile.completed_deliveries,
    )


@router.get("/active", response_model=ActiveDeliveryOut | None)
async def get_active_delivery(
    partner: User = Depends(require_roles(UserRole.DELIVERY)),
    db: AsyncSession = Depends(get_db),
):
    """Returns the partner's current assigned/picked-up run, or null if idle."""
    row = (
        await db.execute(
            select(DeliveryAssignment, Order, Kitchen, User)
            .join(Order, DeliveryAssignment.order_id == Order.id)
            .join(Kitchen, Order.kitchen_id == Kitchen.id)
            .join(User, Order.customer_id == User.id)
            .options(selectinload(Order.items))
            .where(
                DeliveryAssignment.partner_id == partner.id,
                DeliveryAssignment.delivered_at.is_(None),
                DeliveryAssignment.failed_at.is_(None),
                Order.status.in_([OrderStatus.PARTNER_ASSIGNED, OrderStatus.PICKED_UP]),
            )
            .order_by(DeliveryAssignment.assigned_at.desc())
        )
    ).first()

    if not row:
        return None

    assignment, order, kitchen, customer = row
    cod_due = order.total_amount if order.payment_method == PaymentMethod.COD else Decimal("0.00")
    return ActiveDeliveryOut(
        assignment_id=assignment.id,
        order_id=order.id,
        order_code=order.order_code,
        status=order.status,
        kitchen_name=kitchen.name,
        kitchen_address=kitchen.address,
        kitchen_area=kitchen.area,
        customer_name=customer.full_name,
        customer_phone=customer.phone,
        delivery_area=order.delivery_address_snapshot.get("area", ""),
        delivery_address=order.delivery_address_snapshot.get("line1", ""),
        item_count=sum(i.quantity for i in order.items),
        payment_method=order.payment_method,
        payment_status=order.payment_status,
        cod_amount_to_collect=cod_due,
        assigned_at=assignment.assigned_at,
        picked_up_at=assignment.picked_up_at,
    )


@router.post("/location")
async def ping_location(
    current_lat: float = Query(..., ge=-90.0, le=90.0),
    current_lng: float = Query(..., ge=-180.0, le=180.0),
    partner: User = Depends(require_roles(UserRole.DELIVERY)),
    db: AsyncSession = Depends(get_db),
):
    profile = (
        await db.execute(select(DeliveryPartnerProfile).where(DeliveryPartnerProfile.user_id == partner.id))
    ).scalar_one_or_none()
    if not profile:
        raise HTTPException(status_code=404, detail="Delivery partner profile not found")

    profile.current_lat = Decimal(str(current_lat))
    profile.current_lng = Decimal(str(current_lng))
    await db.commit()
    return {
        "partner_id": str(partner.id),
        "current_lat": str(profile.current_lat),
        "current_lng": str(profile.current_lng),
    }