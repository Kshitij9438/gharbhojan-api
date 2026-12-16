from datetime import datetime, timedelta, timezone
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_audit
from app.core.database import get_db
from app.core.security import require_roles
from app.domain.config import get_or_create_platform_config
from app.domain.dispatch import dispatch_waiting_orders
from app.domain.notifications import create_notification, enqueue_push_deliveries
from app.domain.subscriptions import reconcile_failed_subscription_order
from app.models import (
    AccountStatus,
    DeliveryAssignment,
    DeliveryOffer,
    DeliveryOfferStatus,
    DeliveryPartnerProfile,
    FaultAttribution,
    FulfilmentStatus,
    Kitchen,
    KitchenIncident,
    Notification,
    NotificationCategory,
    Order,
    OrderEvent,
    OrderStatus,
    Payment,
    PaymentMethod,
    PaymentStatus,
    Refund,
    UndeliverableResolution,
    User,
    UserRole,
)
from app.schemas.patch3 import ForceCancelOrderRequest
from app.schemas.slice3 import AdminManualAssignRequest, KitchenIncidentOut, UndeliverableResolveRequest

router = APIRouter(prefix="/operations", tags=["operations"])


@router.post("/orders/{order_id}/attribute-undeliverable")
async def resolve_undeliverable_order(
    order_id: uuid.UUID,
    body: UndeliverableResolveRequest,
    request: Request,
    staff: User = Depends(require_roles(UserRole.SUPPORT, UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
):
    """FR-096, FR-070, BR-014, BR-027, BR-028: Fault attribution, refund (order or subscription) & COD safeguard."""
    order = (await db.execute(select(Order).where(Order.id == order_id).with_for_update())).scalar_one_or_none()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.status != OrderStatus.UNDELIVERABLE:
        raise HTTPException(status_code=409, detail="Order is not in 'undeliverable' state")

    existing = (
        await db.execute(select(UndeliverableResolution).where(UndeliverableResolution.order_id == order.id))
    ).scalar_one_or_none()
    if existing:
        raise HTTPException(status_code=409, detail="Undeliverable order already attributed")

    refund_issued = False
    refund_id: str | None = None

    is_sub_order, sub_refund_id = await reconcile_failed_subscription_order(
        db,
        order=order,
        target_status=FulfilmentStatus.MISSED,
        reason=f"Undeliverable subscription meal ({body.fault_attribution.value} fault): {body.reason}",
        issue_refund=(body.fault_attribution != FaultAttribution.CUSTOMER),
    )
    if is_sub_order:
        refund_id = sub_refund_id
        refund_issued = refund_id is not None
    elif (
        body.fault_attribution != FaultAttribution.CUSTOMER
        and order.payment_method == PaymentMethod.UPI
        and order.payment_status == PaymentStatus.PAID
    ):
        paid_payment = (
            await db.execute(
                select(Payment).where(Payment.order_id == order.id, Payment.status == PaymentStatus.PAID)
            )
        ).scalars().first()
        refund = Refund(
            order_id=order.id,
            payment_id=paid_payment.id if paid_payment else None,
            amount=order.total_amount,
            reason=f"Undeliverable ({body.fault_attribution.value} fault): {body.reason}",
        )
        db.add(refund)
        await db.flush()
        refund_id = str(refund.id)
        refund_issued = True

    if body.fault_attribution == FaultAttribution.CUSTOMER and order.payment_method == PaymentMethod.COD:
        customer = (await db.execute(select(User).where(User.id == order.customer_id).with_for_update())).scalar_one()
        cfg = await get_or_create_platform_config(db)
        customer.cod_failed_count += 1
        if customer.cod_failed_count >= cfg.cod_max_failed_before_suspend:
            customer.cod_suspended_until = datetime.now(timezone.utc) + timedelta(days=cfg.cod_suspension_days)

    resolution = UndeliverableResolution(
        order_id=order.id,
        fault_attribution=body.fault_attribution,
        reason=body.reason,
        resolved_by_id=staff.id,
        refund_issued=refund_issued,
    )
    db.add(resolution)
    db.add(
        OrderEvent(
            order_id=order.id,
            status=OrderStatus.UNDELIVERABLE,
            actor_id=staff.id,
            actor_role=staff.role.value,
            note=f"Undeliverable closed — fault: {body.fault_attribution.value} (refund_issued={refund_issued})",
        )
    )
    record_audit(
        db,
        actor=staff,
        action="order.undeliverable_attributed",
        target_type="order",
        target_id=str(order.id),
        reason=body.reason,
        details={
            "fault_attribution": body.fault_attribution.value,
            "refund_issued": refund_issued,
            "refund_id": refund_id,
        },
    )
    await db.commit()

    if refund_id:
        await request.app.state.arq.enqueue_job("process_refund", refund_id)

    return {
        "order_id": str(order.id),
        "fault_attribution": body.fault_attribution.value,
        "refund_issued": refund_issued,
        "refund_id": refund_id,
    }


@router.post("/orders/{order_id}/manual-assign-partner")
async def admin_manual_assign_partner(
    order_id: uuid.UUID,
    body: AdminManualAssignRequest,
    request: Request,
    admin: User = Depends(require_roles(UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
):
    """FR-060, FR-082, FR-091: Manual assignment guarding active/online/idle partner state."""
    order = (await db.execute(select(Order).where(Order.id == order_id).with_for_update())).scalar_one_or_none()
    if not order or order.status != OrderStatus.READY_FOR_PICKUP:
        raise HTTPException(status_code=409, detail="Order must be in 'ready_for_pickup' for manual assignment")

    partner = (
        await db.execute(select(User).where(User.id == body.partner_user_id, User.role == UserRole.DELIVERY))
    ).scalar_one_or_none()
    if not partner:
        raise HTTPException(status_code=404, detail="Delivery partner user not found")
    if partner.status != AccountStatus.ACTIVE:
        raise HTTPException(status_code=409, detail=f"Delivery partner account is '{partner.status.value}'")

    profile = (
        await db.execute(
            select(DeliveryPartnerProfile).where(DeliveryPartnerProfile.user_id == partner.id).with_for_update()
        )
    ).scalar_one_or_none()
    if not profile or not profile.is_online:
        raise HTTPException(status_code=409, detail="Delivery partner is currently offline")

    active_assignment = (
        await db.execute(
            select(DeliveryAssignment).where(
                DeliveryAssignment.partner_id == partner.id,
                DeliveryAssignment.delivered_at.is_(None),
                DeliveryAssignment.failed_at.is_(None),
            )
        )
    ).scalars().first()
    if active_assignment:
        raise HTTPException(status_code=409, detail="Delivery partner already has an active delivery assignment")

    now = datetime.now(timezone.utc)
    pending_offers = (
        await db.execute(
            select(DeliveryOffer).where(
                DeliveryOffer.order_id == order.id,
                DeliveryOffer.status == DeliveryOfferStatus.PENDING,
            )
        )
    ).scalars().all()
    for offer in pending_offers:
        offer.status = DeliveryOfferStatus.EXPIRED
        offer.responded_at = now

    order.status = OrderStatus.PARTNER_ASSIGNED
    db.add(DeliveryAssignment(order_id=order.id, partner_id=partner.id, assigned_at=now))
    db.add(
        OrderEvent(
            order_id=order.id,
            status=OrderStatus.PARTNER_ASSIGNED,
            actor_id=admin.id,
            actor_role=admin.role.value,
            note=f"Admin manually assigned delivery partner {partner.full_name}: {body.reason}",
        )
    )
    record_audit(
        db,
        actor=admin,
        action="order.manual_partner_assigned",
        target_type="order",
        target_id=str(order.id),
        reason=body.reason,
        details={"partner_id": str(partner.id)},
    )
    partner_notif = await create_notification(
        db,
        user_id=partner.id,
        category=NotificationCategory.DELIVERY,
        title=f"Delivery assigned: {order.order_code}",
        body=f"Operations assigned you to pick up {order.order_code} from {order.kitchen_name_snapshot}.",
        entity_type="order",
        entity_id=str(order.id),
        is_transactional=True,
    )
    cust_notif = await create_notification(
        db,
        user_id=order.customer_id,
        category=NotificationCategory.DELIVERY,
        title=f"Partner assigned for {order.order_code}",
        body=f"{partner.full_name} is heading to the kitchen to pick up your meal.",
        entity_type="order",
        entity_id=str(order.id),
        is_transactional=True,
    )
    await db.commit()
    await enqueue_push_deliveries(request.app.state.arq, [partner_notif, cust_notif])
    return {"order_id": str(order.id), "partner_id": str(partner.id), "status": order.status.value}


@router.post("/orders/{order_id}/force-cancel")
async def force_cancel_order(
    order_id: uuid.UUID,
    body: ForceCancelOrderRequest,
    request: Request,
    staff: User = Depends(require_roles(UserRole.ADMIN, UserRole.SUPPORT)),
    db: AsyncSession = Depends(get_db),
):
    """FR-071 & FR-082: Exception cancel with subscription reconciliation, optional refund & rider release."""
    order = (await db.execute(select(Order).where(Order.id == order_id).with_for_update())).scalar_one_or_none()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.status in (OrderStatus.DELIVERED, OrderStatus.CANCELLED, OrderStatus.REJECTED):
        raise HTTPException(
            status_code=409,
            detail=f"Cannot force-cancel order in terminal state '{order.status.value}'",
        )
    if order.status == OrderStatus.UNDELIVERABLE:
        raise HTTPException(
            status_code=409,
            detail="Undeliverable orders must be closed via /operations/orders/{order_id}/attribute-undeliverable",
        )

    now = datetime.now(timezone.utc)
    prior_status = order.status
    order.status = OrderStatus.CANCELLED
    order.failure_reason = f"Force-cancelled by {staff.role.value}: {body.reason}"

    pending_offers = (
        await db.execute(
            select(DeliveryOffer).where(
                DeliveryOffer.order_id == order.id,
                DeliveryOffer.status == DeliveryOfferStatus.PENDING,
            )
        )
    ).scalars().all()
    for offer in pending_offers:
        offer.status = DeliveryOfferStatus.EXPIRED
        offer.responded_at = now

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

    notifs: list[Notification] = []

    active_assignment = (
        await db.execute(
            select(DeliveryAssignment)
            .where(
                DeliveryAssignment.order_id == order.id,
                DeliveryAssignment.delivered_at.is_(None),
                DeliveryAssignment.failed_at.is_(None),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    freed_partner_id: uuid.UUID | None = None
    if active_assignment:
        active_assignment.failed_at = now
        active_assignment.failure_reason = f"Order force-cancelled: {body.reason}"
        freed_partner_id = active_assignment.partner_id
        notifs.append(
            await create_notification(
                db,
                user_id=active_assignment.partner_id,
                category=NotificationCategory.DELIVERY,
                title=f"Assignment cancelled: {order.order_code}",
                body=f"Operations cancelled order {order.order_code}: {body.reason}",
                entity_type="order",
                entity_id=str(order.id),
                is_transactional=True,
            )
        )

    refund_id: str | None = None
    is_sub_order, sub_refund_id = await reconcile_failed_subscription_order(
        db,
        order=order,
        target_status=FulfilmentStatus.CANCELLED,
        reason=f"Support/Admin force-cancelled subscription meal: {body.reason}",
        issue_refund=body.issue_refund,
    )
    if is_sub_order:
        refund_id = sub_refund_id
    elif (
        body.issue_refund
        and order.payment_method == PaymentMethod.UPI
        and order.payment_status == PaymentStatus.PAID
    ):
        paid_payment = (
            await db.execute(
                select(Payment).where(Payment.order_id == order.id, Payment.status == PaymentStatus.PAID)
            )
        ).scalars().first()
        existing_refund = (
            await db.execute(select(Refund).where(Refund.payment_id == paid_payment.id))
            if paid_payment
            else None
        )
        if not (existing_refund and existing_refund.scalar_one_or_none()):
            refund = Refund(
                order_id=order.id,
                payment_id=paid_payment.id if paid_payment else None,
                amount=order.total_amount,
                reason=f"Support/Admin force-cancel refund: {body.reason}",
            )
            db.add(refund)
            await db.flush()
            refund_id = str(refund.id)

    db.add(
        OrderEvent(
            order_id=order.id,
            status=OrderStatus.CANCELLED,
            actor_id=staff.id,
            actor_role=staff.role.value,
            note=f"Force-cancelled from '{prior_status.value}': {body.reason}"
            + (" (refund initiated)" if refund_id else ""),
        )
    )
    record_audit(
        db,
        actor=staff,
        action="order.force_cancelled",
        target_type="order",
        target_id=str(order.id),
        reason=body.reason,
        details={
            "prior_status": prior_status.value,
            "refund_issued": refund_id is not None,
            "refund_id": refund_id,
        },
    )

    kitchen = (await db.execute(select(Kitchen).where(Kitchen.id == order.kitchen_id))).scalar_one()
    notifs.append(
        await create_notification(
            db,
            user_id=order.customer_id,
            category=NotificationCategory.ORDER,
            title=f"Order {order.order_code} cancelled by support",
            body=f"{body.reason}." + (" Full refund initiated." if refund_id else ""),
            entity_type="order",
            entity_id=str(order.id),
            is_transactional=True,
        )
    )
    notifs.append(
        await create_notification(
            db,
            user_id=kitchen.owner_id,
            category=NotificationCategory.ORDER,
            title=f"Order {order.order_code} cancelled by operations",
            body=f"Reason: {body.reason}",
            entity_type="order",
            entity_id=str(order.id),
            is_transactional=True,
        )
    )
    await db.flush()

    if freed_partner_id:
        profile = (
            await db.execute(
                select(DeliveryPartnerProfile).where(DeliveryPartnerProfile.user_id == freed_partner_id)
            )
        ).scalar_one_or_none()
        if profile and profile.is_online:
            cfg = await get_or_create_platform_config(db)
            await dispatch_waiting_orders(
                db, cfg=cfg, arq_pool=request.app.state.arq, out_notifications=notifs
            )

    await db.commit()
    if refund_id:
        await request.app.state.arq.enqueue_job("process_refund", refund_id)
    await enqueue_push_deliveries(request.app.state.arq, notifs)

    return {
        "order_id": str(order.id),
        "status": order.status.value,
        "refund_issued": refund_id is not None,
        "refund_id": refund_id,
    }


@router.get("/kitchens/{kitchen_id}/incidents", response_model=list[KitchenIncidentOut])
async def list_kitchen_incidents(
    kitchen_id: uuid.UUID,
    _: User = Depends(require_roles(UserRole.ADMIN, UserRole.SUPPORT)),
    db: AsyncSession = Depends(get_db),
):
    rows = (
        await db.execute(
            select(KitchenIncident)
            .where(KitchenIncident.kitchen_id == kitchen_id)
            .order_by(KitchenIncident.created_at.desc())
        )
    ).scalars().all()
    return list(rows)