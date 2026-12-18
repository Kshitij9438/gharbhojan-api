import uuid
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_audit
from app.core.database import get_db
from app.core.security import require_roles
from app.domain.config import get_or_create_platform_config
from app.domain.dispatch import DeferredJob, dispatch_waiting_orders, enqueue_deferred_jobs
from app.domain.ledger import credit_order_delivery, post_dispute_refund_reversal
from app.domain.notifications import create_notification, enqueue_push_deliveries
from app.domain.subscriptions import (
    reconcile_failed_subscription_order,
    remaining_refundable_amount,
    remaining_target_refundable_amount,
)
from app.models import (
    AccountStatus,
    CustomerSubscription,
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
    SubscriptionFulfilment,
    SubscriptionPaymentOption,
    UndeliverableResolution,
    User,
    UserRole,
)
from app.schemas.patch3 import DisputeRefundRequest, ForceCancelOrderRequest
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
    """FR-096, FR-070, BR-014, BR-027, BR-028: Fault attribution, capped refund or kitchen credit & COD safeguard."""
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
    kitchen_credited = False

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
        kitchen_credited = (
            body.fault_attribution == FaultAttribution.CUSTOMER
            and order.payment_method == PaymentMethod.UPI
            and order.payment_status == PaymentStatus.PAID
        )
    elif order.payment_method == PaymentMethod.UPI and order.payment_status == PaymentStatus.PAID:
        if body.fault_attribution != FaultAttribution.CUSTOMER:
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
                        reason=f"Undeliverable ({body.fault_attribution.value} fault): {body.reason}",
                    )
                    db.add(refund)
                    await db.flush()
                    refund_id = str(refund.id)
                    refund_issued = True
        else:
            # Customer-fault undeliverable on paid UPI: credit kitchen so funds never strand with the platform
            await credit_order_delivery(
                db,
                order=order,
                reason_prefix="Customer-fault undeliverable order",
            )
            kitchen_credited = True

    if body.fault_attribution == FaultAttribution.CUSTOMER and order.payment_method == PaymentMethod.COD:
        customer = (await db.execute(select(User).where(User.id == order.customer_id).with_for_update())).scalar_one()
        cfg = await get_or_create_platform_config(db)
        customer.cod_failed_count += 1
        if customer.cod_failed_count >= cfg.cod_max_failed_before_suspend:
            customer.cod_suspended_until = datetime.now(UTC) + timedelta(days=cfg.cod_suspension_days)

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
            note=(
                f"Undeliverable closed — fault: {body.fault_attribution.value} "
                f"(refund_issued={refund_issued}, kitchen_credited={kitchen_credited})"
            ),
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
            "kitchen_credited": kitchen_credited,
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
        "kitchen_credited": kitchen_credited,
    }


@router.post("/orders/{order_id}/dispute-refund")
async def issue_dispute_refund(
    order_id: uuid.UUID,
    body: DisputeRefundRequest,
    request: Request,
    staff: User = Depends(require_roles(UserRole.SUPPORT, UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
):
    """FR-071 & OQ-019: Post-delivery or post-attribution dispute refund with per-target cap & optional kitchen debit."""
    order = (await db.execute(select(Order).where(Order.id == order_id).with_for_update())).scalar_one_or_none()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.status not in (OrderStatus.DELIVERED, OrderStatus.UNDELIVERABLE):
        raise HTTPException(
            status_code=409,
            detail=f"Dispute refunds apply to delivered or undeliverable orders (current: '{order.status.value}')",
        )

    # Bug 1: Undeliverable orders must be attributed first so attribute-undeliverable cannot double-refund
    if order.status == OrderStatus.UNDELIVERABLE:
        resolution = (
            await db.execute(select(UndeliverableResolution).where(UndeliverableResolution.order_id == order.id))
        ).scalar_one_or_none()
        if resolution is None:
            raise HTTPException(
                status_code=409,
                detail="Undeliverable order must be attributed via /operations/orders/{order_id}/attribute-undeliverable before issuing a dispute refund",
            )

    linked_f = (
        await db.execute(select(SubscriptionFulfilment).where(SubscriptionFulfilment.order_id == order.id))
    ).scalar_one_or_none()

    paid_payment: Payment | None = None
    sub_id: uuid.UUID | None = None
    default_cap = order.total_amount

    if linked_f is not None:
        sub = (
            await db.execute(
                select(CustomerSubscription)
                .where(CustomerSubscription.id == linked_f.subscription_id)
                .with_for_update()
            )
        ).scalar_one()
        sub_id = sub.id
        if sub.payment_option == SubscriptionPaymentOption.FULL_PLAN:
            paid_payment = (
                await db.execute(
                    select(Payment).where(
                        Payment.subscription_id == sub.id, Payment.status == PaymentStatus.PAID
                    )
                )
            ).scalars().first()
            meal_ids = (
                await db.execute(
                    select(SubscriptionFulfilment.id).where(SubscriptionFulfilment.subscription_id == sub.id)
                )
            ).scalars().all()
            if meal_ids:
                default_cap = (sub.price_snapshot / Decimal(len(meal_ids))).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
        else:
            paid_payment = (
                await db.execute(
                    select(Payment).where(
                        Payment.fulfilment_id == linked_f.id,
                        Payment.status == PaymentStatus.PAID,
                        Payment.method == PaymentMethod.UPI,
                    )
                )
            ).scalars().first()
    else:
        paid_payment = (
            await db.execute(
                select(Payment).where(
                    Payment.order_id == order.id,
                    Payment.status == PaymentStatus.PAID,
                    Payment.method == PaymentMethod.UPI,
                )
            )
        ).scalars().first()

    if not paid_payment:
        raise HTTPException(status_code=409, detail="No paid UPI payment found to refund for this order")

    pay_refundable = await remaining_refundable_amount(db, paid_payment)
    target_refundable = await remaining_target_refundable_amount(
        db,
        max_amount=default_cap,
        order_id=None if linked_f is not None else order.id,
        fulfilment_id=linked_f.id if linked_f is not None else None,
    )
    effective_cap = min(pay_refundable, target_refundable)
    if effective_cap <= Decimal("0.00"):
        raise HTTPException(status_code=409, detail="Order or meal has already been fully refunded")

    if body.amount is not None:
        if body.amount > default_cap:
            raise HTTPException(status_code=422, detail=f"Refund amount cannot exceed ₹{default_cap}")
        if body.amount > effective_cap:
            raise HTTPException(
                status_code=409,
                detail=f"Refund amount exceeds remaining refundable balance ₹{effective_cap}",
            )
        refund_amt = body.amount
    else:
        refund_amt = effective_cap

    refund = Refund(
        order_id=None if linked_f is not None else order.id,
        fulfilment_id=linked_f.id if linked_f is not None else None,
        payment_id=paid_payment.id,
        amount=refund_amt,
        reason=f"Support dispute refund: {body.reason}",
    )
    db.add(refund)
    await db.flush()

    ledger_debited = False
    if body.debit_kitchen:
        rev = await post_dispute_refund_reversal(
            db,
            order=order,
            refund=refund,
            subscription_id=sub_id,
            basis_amount=default_cap,
        )
        ledger_debited = rev is not None

    db.add(
        OrderEvent(
            order_id=order.id,
            status=order.status,
            actor_id=staff.id,
            actor_role=staff.role.value,
            note=f"Support dispute refund of ₹{refund_amt} initiated: {body.reason}",
        )
    )
    record_audit(
        db,
        actor=staff,
        action="order.dispute_refund_issued",
        target_type="order",
        target_id=str(order.id),
        reason=body.reason,
        details={
            "refund_id": str(refund.id),
            "amount": str(refund_amt),
            "debit_kitchen": body.debit_kitchen,
            "ledger_debited": ledger_debited,
        },
    )
    await db.commit()
    await request.app.state.arq.enqueue_job("process_refund", str(refund.id))
    return {
        "order_id": str(order.id),
        "refund_id": str(refund.id),
        "amount": str(refund_amt),
        "ledger_debited": ledger_debited,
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

    now = datetime.now(UTC)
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
    """FR-071 & FR-082: Exception cancel with subscription reconciliation, capped refund, kitchen credit on no-refund, & rider release."""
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

    now = datetime.now(UTC)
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
    deferred_jobs: list[DeferredJob] = []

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
    kitchen_credited = False
    is_sub_order, sub_refund_id = await reconcile_failed_subscription_order(
        db,
        order=order,
        target_status=FulfilmentStatus.CANCELLED,
        reason=f"Support/Admin force-cancelled subscription meal: {body.reason}",
        issue_refund=body.issue_refund,
    )
    if is_sub_order:
        refund_id = sub_refund_id
        kitchen_credited = (
            not body.issue_refund
            and order.payment_method == PaymentMethod.UPI
            and order.payment_status == PaymentStatus.PAID
        )
    elif order.payment_method == PaymentMethod.UPI and order.payment_status == PaymentStatus.PAID:
        if body.issue_refund:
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
                        reason=f"Support/Admin force-cancel refund: {body.reason}",
                    )
                    db.add(refund)
                    await db.flush()
                    refund_id = str(refund.id)
        else:
            # Mirror subscription no-refund policy so paid ordinary funds never strand with the platform
            await credit_order_delivery(
                db,
                order=order,
                reason_prefix="No-refund force-cancelled order",
            )
            kitchen_credited = True

    outcome_note = ""
    if refund_id:
        outcome_note = " (refund initiated)"
    elif kitchen_credited:
        outcome_note = " (closed without refund; kitchen credited)"

    db.add(
        OrderEvent(
            order_id=order.id,
            status=OrderStatus.CANCELLED,
            actor_id=staff.id,
            actor_role=staff.role.value,
            note=f"Force-cancelled from '{prior_status.value}': {body.reason}{outcome_note}",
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
            "kitchen_credited": kitchen_credited,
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
                db,
                cfg=cfg,
                out_notifications=notifs,
                out_deferred_jobs=deferred_jobs,
            )

    await db.commit()
    if refund_id:
        await request.app.state.arq.enqueue_job("process_refund", refund_id)
    await enqueue_deferred_jobs(request.app.state.arq, deferred_jobs)
    await enqueue_push_deliveries(request.app.state.arq, notifs)

    return {
        "order_id": str(order.id),
        "status": order.status.value,
        "refund_issued": refund_id is not None,
        "refund_id": refund_id,
        "kitchen_credited": kitchen_credited,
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