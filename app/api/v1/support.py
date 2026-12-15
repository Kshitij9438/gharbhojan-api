from datetime import datetime, timedelta, timezone
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_audit
from app.core.database import get_db
from app.core.security import require_roles
from app.models import (
    DeliveryAssignment,
    FaultAttribution,
    KitchenIncident,
    Order,
    OrderEvent,
    OrderStatus,
    Payment,
    PaymentMethod,
    PaymentStatus,
    PlatformConfig,
    Refund,
    UndeliverableResolution,
    User,
    UserRole,
)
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
    """FR-096, FR-070, BR-014, BR-027, BR-028: Fault attribution, refund & COD safeguard."""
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
    # FR-070 & BR-014: Full refund of collected UPI payment unless attributed to customer
    if (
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

    # FR-095 & BR-027: Track customer-fault COD failures and suspend COD on repeat offences
    if body.fault_attribution == FaultAttribution.CUSTOMER and order.payment_method == PaymentMethod.COD:
        customer = (await db.execute(select(User).where(User.id == order.customer_id).with_for_update())).scalar_one()
        cfg = (await db.execute(select(PlatformConfig).where(PlatformConfig.key == "default"))).scalar_one()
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
    admin: User = Depends(require_roles(UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
):
    """FR-060 & FR-082: Administrator manual delivery assignment override."""
    order = (await db.execute(select(Order).where(Order.id == order_id).with_for_update())).scalar_one_or_none()
    if not order or order.status != OrderStatus.READY_FOR_PICKUP:
        raise HTTPException(status_code=409, detail="Order must be in 'ready_for_pickup' for manual assignment")

    partner = (
        await db.execute(select(User).where(User.id == body.partner_user_id, User.role == UserRole.DELIVERY))
    ).scalar_one_or_none()
    if not partner:
        raise HTTPException(status_code=404, detail="Delivery partner user not found")

    now = datetime.now(timezone.utc)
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
    await db.commit()
    return {"order_id": str(order.id), "partner_id": str(partner.id), "status": order.status.value}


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