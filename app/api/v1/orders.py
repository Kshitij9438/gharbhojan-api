from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP
import secrets
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, status, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.v1.customer import haversine_km
from app.core.database import get_db
from app.core.security import get_current_user, require_roles
from app.domain.dispatch import dispatch_next_delivery_offer, record_kitchen_incident
from app.domain.order_machine import (
    DomainRuleError,
    assert_payment_window_open,
    customer_cancel_before_acceptance,
    kitchen_accept,
    kitchen_cancel_post_acceptance,
    kitchen_mark_ready,
    kitchen_reject,
    kitchen_start_preparing,
    utcnow,
    validate_cod_eligibility,
)
from app.models import (
    CustomerAddress,
    DeliveryAssignment,
    DeliveryOffer,
    Kitchen,
    KitchenApplicationStatus,
    KitchenIncidentType,
    Locality,
    MenuItem,
    Order,
    OrderEvent,
    OrderItem,
    OrderStatus,
    OrderType,
    Payment,
    PaymentMethod,
    PaymentStatus,
    PlatformConfig,
    Refund,
    User,
    UserRole,
)
from app.schemas.slice2 import (
    KitchenDelayRequest,
    KitchenRejectOrCancelRequest,
    OrderCreateRequest,
    OrderOut,
    PaymentSelectRequest,
    PaymentSelectResponse,
)

router = APIRouter(prefix="/orders", tags=["orders"])


async def _get_config(db: AsyncSession) -> PlatformConfig:
    cfg = (await db.execute(select(PlatformConfig).where(PlatformConfig.key == "default"))).scalar_one_or_none()
    if cfg:
        return cfg
    cfg = PlatformConfig(key="default")
    db.add(cfg)
    await db.flush()
    return cfg


async def _load_order(db: AsyncSession, order_id: uuid.UUID, *, for_update: bool = False) -> Order:
    stmt = select(Order).where(Order.id == order_id)
    if for_update:
        stmt = stmt.with_for_update()
    else:
        stmt = stmt.options(selectinload(Order.items), selectinload(Order.events))
    order = (await db.execute(stmt)).scalar_one_or_none()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    return order


async def _load_order_full(db: AsyncSession, order_id: uuid.UUID) -> Order:
    return (
        await db.execute(
            select(Order)
            .where(Order.id == order_id)
            .options(selectinload(Order.items), selectinload(Order.events))
        )
    ).scalar_one()


async def _assert_kitchen_owns_order(db: AsyncSession, owner: User, order: Order) -> Kitchen:
    kitchen = (await db.execute(select(Kitchen).where(Kitchen.owner_id == owner.id))).scalar_one_or_none()
    if not kitchen or kitchen.id != order.kitchen_id:
        raise HTTPException(status_code=403, detail="You do not have access to this order")
    return kitchen


@router.post("", response_model=OrderOut, status_code=status.HTTP_201_CREATED)
async def place_order(
    body: OrderCreateRequest,
    request: Request,
    customer: User = Depends(require_roles(UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
):
    if body.order_type != OrderType.IMMEDIATE and not body.scheduled_slot:
        raise HTTPException(status_code=422, detail="scheduled_slot is required for scheduled or pre-order meals")

    # 1. Validate customer address
    addr = (
        await db.execute(
            select(CustomerAddress).where(
                CustomerAddress.id == body.address_id, CustomerAddress.user_id == customer.id
            )
        )
    ).scalar_one_or_none()
    if not addr or addr.latitude is None or addr.longitude is None:
        raise HTTPException(status_code=400, detail="Valid delivery address with coordinates is required")

    # 2. Validate kitchen eligibility (FR-034, BR-002, BR-003)
    row = (
        await db.execute(
            select(Kitchen, Locality)
            .join(Locality, Kitchen.locality_id == Locality.id)
            .where(Kitchen.id == body.kitchen_id)
        )
    ).first()
    if not row:
        raise HTTPException(status_code=404, detail="Kitchen not found")
    kitchen, locality = row

    if kitchen.application_status != KitchenApplicationStatus.APPROVED or not kitchen.is_active or not locality.is_active:
        raise HTTPException(status_code=400, detail="Kitchen is not approved or active")
    if body.order_type == OrderType.IMMEDIATE and not kitchen.is_open:
        raise HTTPException(status_code=400, detail="Kitchen is currently closed for immediate orders")

    dist = haversine_km(float(addr.latitude), float(addr.longitude), float(kitchen.latitude), float(kitchen.longitude))
    if dist > float(locality.service_radius_km):
        raise HTTPException(status_code=400, detail="Delivery address is outside this kitchen's serviceable area")

    # 3. Check daily capacity (FR-017)
    now = utcnow()
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    today_count = (
        await db.execute(
            select(func.count(Order.id)).where(
                Order.kitchen_id == kitchen.id,
                Order.created_at >= day_start,
                Order.status.notin_([OrderStatus.REJECTED, OrderStatus.CANCELLED]),
            )
        )
    ).scalar_one()
    if today_count >= kitchen.daily_capacity:
        raise HTTPException(status_code=400, detail="Kitchen has reached its daily order capacity")

    # 4. Validate single-kitchen items, availability & order-type publication (FR-018, FR-019, FR-029)
    requested_ids = {item.menu_item_id for item in body.items}
    menu_rows = (
        await db.execute(
            select(MenuItem).where(
                MenuItem.id.in_(requested_ids),
                MenuItem.kitchen_id == kitchen.id,
                MenuItem.is_active.is_(True),
            )
        )
    ).scalars().all()
    menu_map = {m.id: m for m in menu_rows}
    if len(menu_map) != len(requested_ids):
        raise HTTPException(status_code=400, detail="All items must belong to this single kitchen and be active")

    subtotal = Decimal("0.00")
    order_items: list[OrderItem] = []
    max_prep = 15
    for line in body.items:
        m = menu_map[line.menu_item_id]
        if not m.is_available:
            raise HTTPException(status_code=400, detail=f"Item '{m.name}' is currently unavailable")
        if body.order_type.value not in m.allowed_order_types:
            raise HTTPException(status_code=400, detail=f"Item '{m.name}' is not available for {body.order_type.value} orders")
        subtotal += m.price * line.quantity
        max_prep = max(max_prep, m.prep_time_mins)
        order_items.append(
            OrderItem(
                menu_item_id=m.id,
                item_name=m.name,
                unit_price=m.price,
                quantity=line.quantity,
                is_veg=m.is_veg,
            )
        )

    cfg = await _get_config(db)
    dist_dec = Decimal(str(dist)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    delivery_fee = (locality.base_delivery_fee + (dist_dec * locality.per_km_delivery_fee)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    total_amount = (subtotal + delivery_fee).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    order = Order(
        order_code=f"GHB-{secrets.token_hex(3).upper()}",
        customer_id=customer.id,
        kitchen_id=kitchen.id,
        order_type=body.order_type,
        scheduled_slot=body.scheduled_slot,
        delivery_address_snapshot={
            "label": addr.label,
            "line1": addr.line1,
            "landmark": addr.landmark,
            "area": addr.area,
            "city": addr.city,
            "pincode": addr.pincode,
            "lat": str(addr.latitude),
            "lng": str(addr.longitude),
        },
        kitchen_name_snapshot=kitchen.name,
        distance_km=dist_dec,
        subtotal=subtotal,
        delivery_fee=delivery_fee,
        commission_rate_snapshot=cfg.commission_rate,
        total_amount=total_amount,
        status=OrderStatus.WAITING_ACCEPTANCE,
        payment_status=PaymentStatus.UNSELECTED,
        acceptance_deadline_at=now + timedelta(seconds=cfg.kitchen_accept_seconds),
        prep_estimate_mins=max_prep,
        items=order_items,
        events=[
            OrderEvent(
                status=OrderStatus.WAITING_ACCEPTANCE,
                actor_id=customer.id,
                actor_role=customer.role.value,
                note=f"Order placed; waiting for kitchen acceptance ({cfg.kitchen_accept_seconds}s window)",
            )
        ],
    )
    db.add(order)
    await db.commit()

    # Schedule authoritative 2-minute kitchen timeout job
    await request.app.state.arq.enqueue_job(
        "expire_unaccepted_order",
        str(order.id),
        _defer_by=timedelta(seconds=cfg.kitchen_accept_seconds),
    )

    return await _load_order_full(db, order.id)

@router.get("", response_model=list[OrderOut])
async def list_orders(
    status_filter: OrderStatus | None = Query(default=None, alias="status"),
    kitchen_id: uuid.UUID | None = None,
    customer_id: uuid.UUID | None = None,
    limit: int = Query(default=50, ge=1, le=100),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Role-scoped order list for Customer, Kitchen, Delivery, Support & Admin."""
    stmt = (
        select(Order)
        .options(selectinload(Order.items), selectinload(Order.events))
        .order_by(Order.created_at.desc())
        .limit(limit)
    )

    if user.role == UserRole.CUSTOMER:
        stmt = stmt.where(Order.customer_id == user.id)
    elif user.role == UserRole.KITCHEN:
        kitchen = (await db.execute(select(Kitchen).where(Kitchen.owner_id == user.id))).scalar_one_or_none()
        if not kitchen:
            return []
        stmt = stmt.where(Order.kitchen_id == kitchen.id)
    elif user.role == UserRole.DELIVERY:
        stmt = stmt.join(DeliveryAssignment, DeliveryAssignment.order_id == Order.id).where(
            DeliveryAssignment.partner_id == user.id
        )
    else:
        # Admin & Support can filter across orders for case lookup (FR-078)
        if kitchen_id:
            stmt = stmt.where(Order.kitchen_id == kitchen_id)
        if customer_id:
            stmt = stmt.where(Order.customer_id == customer_id)

    if status_filter is not None:
        stmt = stmt.where(Order.status == status_filter)

    rows = (await db.execute(stmt)).scalars().all()
    return list(rows)
@router.get("/{order_id}", response_model=OrderOut)
async def get_order(
    order_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    order = await _load_order(db, order_id)
    if user.role == UserRole.CUSTOMER and order.customer_id != user.id:
        raise HTTPException(status_code=403, detail="Access denied")
    if user.role == UserRole.KITCHEN:
        await _assert_kitchen_owns_order(db, user, order)
    if user.role == UserRole.DELIVERY:
        has_assignment = (
            await db.execute(
                select(DeliveryAssignment.id).where(
                    DeliveryAssignment.order_id == order.id,
                    DeliveryAssignment.partner_id == user.id,
                )
            )
        ).scalar_one_or_none()
        has_offer = (
            await db.execute(
                select(DeliveryOffer.id).where(
                    DeliveryOffer.order_id == order.id,
                    DeliveryOffer.partner_id == user.id,
                )
            )
        ).scalar_one_or_none()
        if not has_assignment and not has_offer:
            raise HTTPException(status_code=403, detail="Access denied")
    return order


@router.post("/{order_id}/cancel", response_model=OrderOut)
async def customer_cancel_order(
    order_id: uuid.UUID,
    customer: User = Depends(require_roles(UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
):
    order = await _load_order(db, order_id, for_update=True)
    if order.customer_id != customer.id:
        raise HTTPException(status_code=403, detail="Access denied")

    customer_cancel_before_acceptance(order, utcnow())
    db.add(
        OrderEvent(
            order_id=order.id,
            status=OrderStatus.CANCELLED,
            actor_id=customer.id,
            actor_role=customer.role.value,
            note="Cancelled by customer before kitchen acceptance",
        )
    )
    await db.commit()
    return await _load_order_full(db, order.id)


@router.post("/{order_id}/kitchen/accept", response_model=OrderOut)
async def accept_order(
    order_id: uuid.UUID,
    request: Request,
    owner: User = Depends(require_roles(UserRole.KITCHEN)),
    db: AsyncSession = Depends(get_db),
):
    order = await _load_order(db, order_id, for_update=True)
    await _assert_kitchen_owns_order(db, owner, order)
    cfg = await _get_config(db)

    try:
        kitchen_accept(order, cfg, utcnow())
    except DomainRuleError as exc:
        if exc.code == "ACCEPTANCE_EXPIRED":
            db.add(OrderEvent(order_id=order.id, status=OrderStatus.REJECTED, actor_role="system", note=exc.message))
            await record_kitchen_incident(
                db,
                kitchen_id=order.kitchen_id,
                order_id=order.id,
                incident_type=KitchenIncidentType.ACCEPTANCE_TIMEOUT,
                cfg=cfg,
            )
            await db.commit()
        raise

    db.add(
        OrderEvent(
            order_id=order.id,
            status=OrderStatus.PAYMENT_PENDING,
            actor_id=owner.id,
            actor_role=owner.role.value,
            note=f"Kitchen accepted; customer has {cfg.upi_payment_seconds}s to select COD or pay via UPI",
        )
    )
    await db.commit()

    # Schedule authoritative 5-minute payment expiry job
    await request.app.state.arq.enqueue_job(
        "expire_unpaid_order",
        str(order.id),
        _defer_by=timedelta(seconds=cfg.upi_payment_seconds),
    )
    return await _load_order_full(db, order.id)


@router.post("/{order_id}/kitchen/reject", response_model=OrderOut)
async def reject_order(
    order_id: uuid.UUID,
    body: KitchenRejectOrCancelRequest,
    owner: User = Depends(require_roles(UserRole.KITCHEN)),
    db: AsyncSession = Depends(get_db),
):
    order = await _load_order(db, order_id, for_update=True)
    await _assert_kitchen_owns_order(db, owner, order)

    kitchen_reject(order, body.reason)
    db.add(
        OrderEvent(
            order_id=order.id,
            status=OrderStatus.REJECTED,
            actor_id=owner.id,
            actor_role=owner.role.value,
            note=f"Rejected by kitchen: {body.reason}",
        )
    )
    await db.commit()
    return await _load_order_full(db, order.id)


@router.post("/{order_id}/payment/select", response_model=PaymentSelectResponse)
async def select_payment_method(
    order_id: uuid.UUID,
    body: PaymentSelectRequest,
    customer: User = Depends(require_roles(UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
):
    order = await _load_order(db, order_id, for_update=True)
    if order.customer_id != customer.id:
        raise HTTPException(status_code=403, detail="Access denied")

    now = utcnow()
    try:
        assert_payment_window_open(order, now)
    except DomainRuleError as exc:
        if exc.code == "PAYMENT_WINDOW_EXPIRED":
            db.add(OrderEvent(order_id=order.id, status=OrderStatus.CANCELLED, actor_role="system", note=exc.message))
            await db.commit()
        raise

    cfg = await _get_config(db)
    provider_ref: str | None = None

    if body.method == PaymentMethod.COD:
        completed_count = (
            await db.execute(
                select(func.count(Order.id)).where(
                    Order.customer_id == customer.id, Order.status == OrderStatus.DELIVERED
                )
            )
        ).scalar_one()
        validate_cod_eligibility(order, customer, completed_count, cfg, now)

        order.payment_method = PaymentMethod.COD
        order.payment_status = PaymentStatus.COD_SELECTED
        order.status = OrderStatus.PAYMENT_CONFIRMED
        db.add(
            Payment(
                order_id=order.id,
                method=PaymentMethod.COD,
                amount=order.total_amount,
                status=PaymentStatus.COD_SELECTED,
            )
        )
        db.add(
            OrderEvent(
                order_id=order.id,
                status=OrderStatus.PAYMENT_CONFIRMED,
                actor_id=customer.id,
                actor_role=customer.role.value,
                note="Cash on Delivery selected; kitchen unlocked to start preparation",
            )
        )
    else:
        # UPI intent created — stays PAYMENT_PENDING until verified server-to-server webhook (FR-046)
        provider_ref = f"UPI_DEV_{secrets.token_hex(6).upper()}"
        order.payment_method = PaymentMethod.UPI
        order.payment_status = PaymentStatus.PENDING
        db.add(
            Payment(
                order_id=order.id,
                method=PaymentMethod.UPI,
                amount=order.total_amount,
                status=PaymentStatus.PENDING,
                provider_reference=provider_ref,
            )
        )
        db.add(
            OrderEvent(
                order_id=order.id,
                status=OrderStatus.PAYMENT_PENDING,
                actor_id=customer.id,
                actor_role=customer.role.value,
                note=f"UPI payment initiated (ref: {provider_ref}); awaiting gateway verification",
            )
        )

    await db.commit()
    return PaymentSelectResponse(order=await _load_order_full(db, order.id), provider_reference=provider_ref)


@router.post("/{order_id}/kitchen/prepare", response_model=OrderOut)
async def start_preparing(
    order_id: uuid.UUID,
    owner: User = Depends(require_roles(UserRole.KITCHEN)),
    db: AsyncSession = Depends(get_db),
):
    order = await _load_order(db, order_id, for_update=True)
    await _assert_kitchen_owns_order(db, owner, order)

    kitchen_start_preparing(order)
    db.add(
        OrderEvent(
            order_id=order.id,
            status=OrderStatus.PREPARING,
            actor_id=owner.id,
            actor_role=owner.role.value,
            note=f"Kitchen started preparing (est. {order.prep_estimate_mins} mins)",
        )
    )
    await db.commit()
    return await _load_order_full(db, order.id)


@router.post("/{order_id}/kitchen/delay", response_model=OrderOut)
async def report_prep_delay(
    order_id: uuid.UUID,
    body: KitchenDelayRequest,
    owner: User = Depends(require_roles(UserRole.KITCHEN)),
    db: AsyncSession = Depends(get_db),
):
    order = await _load_order(db, order_id, for_update=True)
    await _assert_kitchen_owns_order(db, owner, order)
    if order.status not in (OrderStatus.PAYMENT_CONFIRMED, OrderStatus.PREPARING):
        raise HTTPException(status_code=409, detail="Delay can only be reported during confirmed/preparing states")

    order.prep_estimate_mins = body.revised_prep_mins
    order.delay_note = body.delay_note
    db.add(
        OrderEvent(
            order_id=order.id,
            status=order.status,
            actor_id=owner.id,
            actor_role=owner.role.value,
            note=f"Kitchen delay reported: {body.revised_prep_mins} mins — {body.delay_note}",
        )
    )
    await db.commit()
    return await _load_order_full(db, order.id)


@router.post("/{order_id}/kitchen/ready", response_model=OrderOut)
async def mark_ready_for_pickup(
    order_id: uuid.UUID,
    request: Request,
    owner: User = Depends(require_roles(UserRole.KITCHEN)),
    db: AsyncSession = Depends(get_db),
):
    order = await _load_order(db, order_id, for_update=True)
    await _assert_kitchen_owns_order(db, owner, order)

    kitchen_mark_ready(order)
    db.add(
        OrderEvent(
            order_id=order.id,
            status=OrderStatus.READY_FOR_PICKUP,
            actor_id=owner.id,
            actor_role=owner.role.value,
            note="Meal packed and ready for delivery pickup",
        )
    )
    cfg = await _get_config(db)
    await dispatch_next_delivery_offer(db, order=order, cfg=cfg, arq_pool=request.app.state.arq)
    await db.commit()
    return await _load_order_full(db, order.id)


@router.post("/{order_id}/kitchen/cancel", response_model=OrderOut)
async def kitchen_cancel_after_accept(
    order_id: uuid.UUID,
    body: KitchenRejectOrCancelRequest,
    owner: User = Depends(require_roles(UserRole.KITCHEN)),
    db: AsyncSession = Depends(get_db),
):
    order = await _load_order(db, order_id, for_update=True)
    await _assert_kitchen_owns_order(db, owner, order)

    needs_refund = kitchen_cancel_post_acceptance(order, body.reason)
    if needs_refund:
        paid_payment = (
            await db.execute(
                select(Payment).where(Payment.order_id == order.id, Payment.status == PaymentStatus.PAID)
            )
        ).scalars().first()
        db.add(
            Refund(
                order_id=order.id,
                payment_id=paid_payment.id if paid_payment else None,
                amount=order.total_amount,
                reason=f"Full refund — kitchen cancelled after acceptance: {body.reason}",
            )
        )

    db.add(
        OrderEvent(
            order_id=order.id,
            status=OrderStatus.CANCELLED,
            actor_id=owner.id,
            actor_role=owner.role.value,
            note=f"Cancelled by kitchen after acceptance: {body.reason}"
            + (" (full refund initiated)" if needs_refund else ""),
        )
    )
    cfg = await _get_config(db)
    await record_kitchen_incident(
        db,
        kitchen_id=order.kitchen_id,
        order_id=order.id,
        incident_type=KitchenIncidentType.POST_ACCEPTANCE_CANCEL,
        cfg=cfg,
    )
    await db.commit()
    return await _load_order_full(db, order.id)