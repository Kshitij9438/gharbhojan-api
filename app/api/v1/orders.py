import secrets
import uuid
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.audit import record_audit
from app.core.config import settings
from app.core.database import get_db
from app.core.idempotency import claim_idempotency_key, complete_idempotency_record
from app.core.security import get_current_user, require_roles
from app.domain.capacity import count_kitchen_daily_load
from app.domain.config import get_or_create_platform_config
from app.domain.dispatch import (
    DeferredJob,
    dispatch_next_delivery_offer,
    enqueue_deferred_jobs,
    record_kitchen_incident,
)
from app.domain.geo import (
    WEEKDAY_NAMES,
    extract_slot_time,
    haversine_km,
    is_fssai_valid,
    is_within_operating_hours,
    ist_now,
    ist_today,
    match_meal_slot,
)
from app.domain.notifications import create_notification, enqueue_push_deliveries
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
from app.domain.refunds import create_capped_order_refund, expire_pending_payments
from app.domain.subscriptions import reconcile_failed_subscription_order
from app.integrations import ProviderError, get_payment_provider, get_routing_provider
from app.models import (
    CustomerAddress,
    DeliveryAssignment,
    DeliveryOffer,
    DeliveryPartnerProfile,
    FulfilmentStatus,
    Kitchen,
    KitchenApplicationStatus,
    KitchenIncidentType,
    Locality,
    MenuItem,
    Notification,
    NotificationCategory,
    Order,
    OrderEvent,
    OrderItem,
    OrderStatus,
    OrderType,
    Payment,
    PaymentMethod,
    PaymentStatus,
    Refund,
    SubscriptionFulfilment,
    User,
    UserRole,
)
from app.schemas.slice2 import (
    KitchenDelayRequest,
    KitchenRejectOrCancelRequest,
    OrderCreateRequest,
    OrderOut,
    OrderQuoteItemOut,
    OrderQuoteOut,
    PaymentSelectRequest,
    PaymentSelectResponse,
    RefundOut,
)

router = APIRouter(prefix="/orders", tags=["orders"])


def _serialize_order(
    order: Order,
    role: UserRole,
    *,
    has_accepted_assignment: bool = False,
) -> OrderOut:
    """INT-004: Redact doorstep address & precise GPS coordinates for unauthorized roles or non-active runs."""
    out = OrderOut.model_validate(order)
    snap = dict(out.delivery_address_snapshot)
    is_active_delivery = order.status in (OrderStatus.PARTNER_ASSIGNED, OrderStatus.PICKED_UP)
    if role == UserRole.KITCHEN or (
        role == UserRole.DELIVERY and not (has_accepted_assignment and is_active_delivery)
    ):
        out.delivery_address_snapshot = {
            "area": snap.get("area"),
            "city": snap.get("city"),
            "pincode": snap.get("pincode"),
        }
    return out


async def _load_order(db: AsyncSession, order_id: uuid.UUID, *, for_update: bool = False) -> Order:
    stmt = select(Order).where(Order.id == order_id)
    if for_update:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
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
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


async def _assert_kitchen_owns_order(db: AsyncSession, owner: User, order: Order) -> Kitchen:
    kitchen = (await db.execute(select(Kitchen).where(Kitchen.owner_id == owner.id))).scalar_one_or_none()
    if not kitchen or kitchen.id != order.kitchen_id:
        raise HTTPException(status_code=403, detail="You do not have access to this order")
    return kitchen


def _assert_kitchen_active_and_compliant(kitchen: Kitchen, action: str) -> None:
    """FR-010, FR-011, NFR-018: Suspended or FSSAI-lapsed kitchens cannot accept, prepare, or dispatch."""
    if kitchen.application_status != KitchenApplicationStatus.APPROVED or not kitchen.is_active:
        raise HTTPException(status_code=403, detail=f"Suspended or inactive kitchen cannot {action}")
    if not is_fssai_valid(kitchen.fssai_valid_until):
        raise HTTPException(
            status_code=403,
            detail=f"Kitchen with missing or expired FSSAI licence cannot {action}",
        )


@router.post("/quote", response_model=OrderQuoteOut)
async def quote_order(
    body: OrderCreateRequest,
    customer: User = Depends(require_roles(UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
):
    """FR-030, FR-033, FR-095: Preview exact item totals, routed delivery fee & COD eligibility before checkout."""
    today_ist = ist_today()
    if body.order_type == OrderType.IMMEDIATE:
        service_date = today_ist
    else:
        if not body.scheduled_slot:
            raise HTTPException(status_code=422, detail="scheduled_slot is required for scheduled or pre-order meals")
        service_date = body.scheduled_date or (
            today_ist if body.order_type == OrderType.SCHEDULED else today_ist + timedelta(days=1)
        )
        if service_date < today_ist:
            raise HTTPException(status_code=422, detail="scheduled_date cannot be in the past")
        if body.order_type == OrderType.PREORDER and service_date <= today_ist:
            raise HTTPException(status_code=422, detail="Pre-orders must be scheduled for a future date (IST)")

    addr = (
        await db.execute(
            select(CustomerAddress).where(
                CustomerAddress.id == body.address_id, CustomerAddress.user_id == customer.id
            )
        )
    ).scalar_one_or_none()
    if not addr or addr.latitude is None or addr.longitude is None:
        raise HTTPException(status_code=400, detail="Valid delivery address with coordinates is required")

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
    if not is_fssai_valid(kitchen.fssai_valid_until):
        raise HTTPException(status_code=400, detail="Kitchen FSSAI licence has expired")
    if body.order_type == OrderType.IMMEDIATE and not kitchen.is_open:
        raise HTTPException(status_code=400, detail="Kitchen is currently closed for immediate orders")

    service_day = WEEKDAY_NAMES[service_date.weekday()]
    if service_day not in (kitchen.operating_days or []):
        raise HTTPException(status_code=400, detail=f"Kitchen does not operate on {service_day}")
    if body.order_type == OrderType.IMMEDIATE and not is_within_operating_hours(
        kitchen.operating_hours, ist_now().time()
    ):
        raise HTTPException(status_code=400, detail=f"Kitchen is outside operating hours ({kitchen.operating_hours})")

    matched_slot: str | None = None
    if body.order_type != OrderType.IMMEDIATE:
        matched_slot = match_meal_slot(body.scheduled_slot or "", kitchen.meal_slots)
        if matched_slot is None:
            raise HTTPException(
                status_code=400,
                detail=f"Slot '{body.scheduled_slot}' is not supported by this kitchen (available: {kitchen.meal_slots})",
            )
        slot_time = extract_slot_time(body.scheduled_slot or "")
        if slot_time is not None and not is_within_operating_hours(kitchen.operating_hours, slot_time):
            raise HTTPException(
                status_code=400,
                detail=f"Requested slot time '{body.scheduled_slot}' is outside kitchen operating hours ({kitchen.operating_hours})",
            )

    straight_dist = haversine_km(
        float(addr.latitude), float(addr.longitude), float(kitchen.latitude), float(kitchen.longitude)
    )
    if straight_dist > float(locality.service_radius_km):
        raise HTTPException(status_code=400, detail="Delivery address is outside this kitchen's serviceable area")

    day_count = await count_kitchen_daily_load(db, kitchen_id=kitchen.id, service_date=service_date)
    if day_count >= kitchen.daily_capacity:
        raise HTTPException(
            status_code=400,
            detail=f"Kitchen has reached its daily order capacity for {service_date.isoformat()}",
        )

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
    max_prep = 15
    quote_items: list[OrderQuoteItemOut] = []
    for line in body.items:
        m = menu_map[line.menu_item_id]
        if not m.is_available:
            raise HTTPException(status_code=400, detail=f"Item '{m.name}' is currently unavailable")
        if body.order_type.value not in m.allowed_order_types:
            raise HTTPException(status_code=400, detail=f"Item '{m.name}' is not available for {body.order_type.value} orders")
        if matched_slot is not None and m.meal_slots and matched_slot not in m.meal_slots:
            raise HTTPException(
                status_code=400,
                detail=f"Item '{m.name}' is not available for the '{matched_slot}' meal slot",
            )
        line_total = (m.price * line.quantity).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        subtotal += line_total
        max_prep = max(max_prep, m.prep_time_mins)
        quote_items.append(
            OrderQuoteItemOut(
                menu_item_id=m.id,
                item_name=m.name,
                unit_price=m.price,
                quantity=line.quantity,
                line_total=line_total,
                is_veg=m.is_veg,
            )
        )

    cfg = await get_or_create_platform_config(db)
    route = await get_routing_provider().compute_route(
        origin_lat=float(kitchen.latitude),
        origin_lng=float(kitchen.longitude),
        dest_lat=float(addr.latitude),
        dest_lng=float(addr.longitude),
    )
    dist_dec = route.distance_km
    delivery_fee = (locality.base_delivery_fee + (dist_dec * locality.per_km_delivery_fee)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    total_amount = (subtotal + delivery_fee).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    completed_count = (
        await db.execute(
            select(func.count(Order.id)).where(
                Order.customer_id == customer.id, Order.status == OrderStatus.DELIVERED
            )
        )
    ).scalar_one()
    cod_eligible = True
    cod_reason: str | None = None
    now = utcnow()
    if total_amount > cfg.max_cod_amount:
        cod_eligible, cod_reason = False, f"COD is not available above ₹{cfg.max_cod_amount}"
    elif cfg.cod_require_prepaid_first_order and completed_count == 0:
        cod_eligible, cod_reason = False, "First order must be prepaid via UPI"
    elif customer.cod_suspended_until and customer.cod_suspended_until > now:
        cod_eligible, cod_reason = False, "COD is temporarily suspended on your account"

    return OrderQuoteOut(
        kitchen_id=kitchen.id,
        kitchen_name=kitchen.name,
        order_type=body.order_type,
        service_date=service_date,
        scheduled_slot=body.scheduled_slot,
        distance_km=dist_dec,
        subtotal=subtotal,
        delivery_fee=delivery_fee,
        total_amount=total_amount,
        estimated_prep_mins=max_prep,
        estimated_travel_mins=route.duration_mins,
        routing_provider=route.provider,
        cod_eligible=cod_eligible,
        cod_ineligible_reason=cod_reason,
        items=quote_items,
    )


@router.post("", response_model=OrderOut, status_code=status.HTTP_201_CREATED)
async def place_order(
    body: OrderCreateRequest,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    customer: User = Depends(require_roles(UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
):
    idem = await claim_idempotency_key(
        db,
        user_id=customer.id,
        endpoint="POST /api/v1/orders",
        raw_key=idempotency_key,
        body=body,
    )
    if idem.replay_response is not None:
        return idem.replay_response

    today_ist = ist_today()
    if body.order_type == OrderType.IMMEDIATE:
        service_date = today_ist
    else:
        if not body.scheduled_slot:
            raise HTTPException(status_code=422, detail="scheduled_slot is required for scheduled or pre-order meals")
        service_date = body.scheduled_date or (
            today_ist if body.order_type == OrderType.SCHEDULED else today_ist + timedelta(days=1)
        )
        if service_date < today_ist:
            raise HTTPException(status_code=422, detail="scheduled_date cannot be in the past")
        if body.order_type == OrderType.PREORDER and service_date <= today_ist:
            raise HTTPException(status_code=422, detail="Pre-orders must be scheduled for a future date (IST)")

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

    # 2. Pre-read kitchen coordinates & compute external route BEFORE acquiring Kitchen row lock
    coord_row = (
        await db.execute(
            select(Kitchen.latitude, Kitchen.longitude, Locality.service_radius_km)
            .join(Locality, Kitchen.locality_id == Locality.id)
            .where(Kitchen.id == body.kitchen_id)
        )
    ).first()
    if not coord_row:
        raise HTTPException(status_code=404, detail="Kitchen not found")
    k_lat, k_lng, service_radius_km = coord_row

    straight_dist = haversine_km(float(addr.latitude), float(addr.longitude), float(k_lat), float(k_lng))
    if straight_dist > float(service_radius_km):
        raise HTTPException(status_code=400, detail="Delivery address is outside this kitchen's serviceable area")

    route = await get_routing_provider().compute_route(
        origin_lat=float(k_lat),
        origin_lng=float(k_lng),
        dest_lat=float(addr.latitude),
        dest_lng=float(addr.longitude),
    )

    # 3. Lock Kitchen row for serialized daily capacity enforcement & validate eligibility
    row = (
        await db.execute(
            select(Kitchen, Locality)
            .join(Locality, Kitchen.locality_id == Locality.id)
            .where(Kitchen.id == body.kitchen_id)
            .with_for_update(of=Kitchen)
        )
    ).first()
    if not row:
        raise HTTPException(status_code=404, detail="Kitchen not found")
    kitchen, locality = row

    if kitchen.application_status != KitchenApplicationStatus.APPROVED or not kitchen.is_active or not locality.is_active:
        raise HTTPException(status_code=400, detail="Kitchen is not approved or active")
    if not is_fssai_valid(kitchen.fssai_valid_until):
        raise HTTPException(status_code=400, detail="Kitchen FSSAI licence has expired")
    if body.order_type == OrderType.IMMEDIATE and not kitchen.is_open:
        raise HTTPException(status_code=400, detail="Kitchen is currently closed for immediate orders")

    # FR-016/FR-019/FR-034: Fail-closed operating days, operating hours & slot-time validation
    service_day = WEEKDAY_NAMES[service_date.weekday()]
    if service_day not in (kitchen.operating_days or []):
        raise HTTPException(status_code=400, detail=f"Kitchen does not operate on {service_day}")
    if body.order_type == OrderType.IMMEDIATE and not is_within_operating_hours(
        kitchen.operating_hours, ist_now().time()
    ):
        raise HTTPException(
            status_code=400,
            detail=f"Kitchen is outside operating hours ({kitchen.operating_hours})",
        )

    matched_slot: str | None = None
    if body.order_type != OrderType.IMMEDIATE:
        matched_slot = match_meal_slot(body.scheduled_slot or "", kitchen.meal_slots)
        if matched_slot is None:
            raise HTTPException(
                status_code=400,
                detail=f"Slot '{body.scheduled_slot}' is not supported by this kitchen (available: {kitchen.meal_slots})",
            )
        slot_time = extract_slot_time(body.scheduled_slot or "")
        if slot_time is not None and not is_within_operating_hours(kitchen.operating_hours, slot_time):
            raise HTTPException(
                status_code=400,
                detail=f"Requested slot time '{body.scheduled_slot}' is outside kitchen operating hours ({kitchen.operating_hours})",
            )

    # 4. Check IST service_date daily capacity under kitchen row lock (FR-017)
    now = utcnow()
    day_count = await count_kitchen_daily_load(db, kitchen_id=kitchen.id, service_date=service_date)
    if day_count >= kitchen.daily_capacity:
        raise HTTPException(
            status_code=400,
            detail=f"Kitchen has reached its daily order capacity for {service_date.isoformat()}",
        )

    # 5. Validate single-kitchen items, availability, order-type & slot publication (FR-018, FR-019, FR-029)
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
        if matched_slot is not None and m.meal_slots and matched_slot not in m.meal_slots:
            raise HTTPException(
                status_code=400,
                detail=f"Item '{m.name}' is not available for the '{matched_slot}' meal slot",
            )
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

    cfg = await get_or_create_platform_config(db)
    dist_dec = route.distance_km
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
        service_date=service_date,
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
        status=OrderStatus.PAYMENT_PENDING,
        payment_status=PaymentStatus.UNSELECTED,
        payment_deadline_at=now + timedelta(seconds=cfg.upi_payment_seconds),
        acceptance_deadline_at=now + timedelta(seconds=cfg.upi_payment_seconds + cfg.kitchen_accept_seconds),
        prep_estimate_mins=max_prep,
        items=order_items,
        events=[
            OrderEvent(
                status=OrderStatus.PAYMENT_PENDING,
                actor_id=customer.id,
                actor_role=customer.role.value,
                note=(
                    f"Order created; complete payment (UPI or COD) within "
                    f"{cfg.upi_payment_seconds}s to notify the kitchen"
                ),
            )
        ],
    )
    db.add(order)
    await db.flush()

    serialized = _serialize_order(await _load_order_full(db, order.id), customer.role)
    complete_idempotency_record(
        idem.record,
        status_code=status.HTTP_201_CREATED,
        response_body=serialized.model_dump(mode="json"),
    )
    await db.commit()

    await request.app.state.arq.enqueue_job(
        "expire_unpaid_order",
        str(order.id),
        _defer_by=timedelta(seconds=cfg.upi_payment_seconds),
    )

    return serialized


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

    has_accepted_assignment = False
    if user.role == UserRole.CUSTOMER:
        stmt = stmt.where(Order.customer_id == user.id)
    elif user.role == UserRole.KITCHEN:
        kitchen = (await db.execute(select(Kitchen).where(Kitchen.owner_id == user.id))).scalar_one_or_none()
        if not kitchen:
            return []
        stmt = stmt.where(
            Order.kitchen_id == kitchen.id,
            Order.status != OrderStatus.PAYMENT_PENDING,
        )
    elif user.role == UserRole.DELIVERY:
        has_accepted_assignment = True
        stmt = stmt.join(DeliveryAssignment, DeliveryAssignment.order_id == Order.id).where(
            DeliveryAssignment.partner_id == user.id,
            DeliveryAssignment.failed_at.is_(None),
        )
    else:
        if kitchen_id:
            stmt = stmt.where(Order.kitchen_id == kitchen_id)
        if customer_id:
            stmt = stmt.where(Order.customer_id == customer_id)

    if status_filter is not None:
        stmt = stmt.where(Order.status == status_filter)

    rows = (await db.execute(stmt)).scalars().all()
    result = [_serialize_order(o, user.role, has_accepted_assignment=has_accepted_assignment) for o in rows]

    if user.role == UserRole.SUPPORT:
        record_audit(
            db,
            actor=user,
            action="support.orders_listed",
            target_type="order",
            target_id=str(customer_id or kitchen_id or "all"),
            details={"count": len(result), "status": status_filter.value if status_filter else None},
        )
        await db.commit()

    return result


@router.get("/{order_id}", response_model=OrderOut)
async def get_order(
    order_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    order = await _load_order(db, order_id)
    has_accepted_assignment = False

    if user.role == UserRole.CUSTOMER and order.customer_id != user.id:
        raise HTTPException(status_code=403, detail="Access denied")
    if user.role == UserRole.KITCHEN:
        await _assert_kitchen_owns_order(db, user, order)
        if order.status == OrderStatus.PAYMENT_PENDING and order.accepted_at is None:
            raise HTTPException(status_code=404, detail="Order not found")
    if user.role == UserRole.DELIVERY:
        has_assignment = (
            await db.execute(
                select(DeliveryAssignment.id).where(
                    DeliveryAssignment.order_id == order.id,
                    DeliveryAssignment.partner_id == user.id,
                    DeliveryAssignment.failed_at.is_(None),
                )
            )
        ).scalars().first()
        has_offer = (
            await db.execute(
                select(DeliveryOffer.id).where(
                    DeliveryOffer.order_id == order.id,
                    DeliveryOffer.partner_id == user.id,
                )
            )
        ).scalars().first()
        if not has_assignment and not has_offer:
            raise HTTPException(status_code=403, detail="Access denied")
        has_accepted_assignment = has_assignment is not None

    result = _serialize_order(order, user.role, has_accepted_assignment=has_accepted_assignment)

    if user.role == UserRole.SUPPORT:
        record_audit(
            db,
            actor=user,
            action="support.order_viewed",
            target_type="order",
            target_id=str(order.id),
            details={"order_code": order.order_code},
        )
        await db.commit()

    return result


@router.get("/{order_id}/tracking")
async def get_order_tracking(
    order_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """FR-063: Live rider coordinates and routed ETA strictly during active delivery legs."""
    order = await _load_order(db, order_id)
    if user.role == UserRole.KITCHEN:
        raise HTTPException(status_code=403, detail="Kitchen accounts cannot access live rider tracking")
    if user.role == UserRole.CUSTOMER and order.customer_id != user.id:
        raise HTTPException(status_code=403, detail="Access denied")

    if order.status not in (OrderStatus.PARTNER_ASSIGNED, OrderStatus.PICKED_UP):
        return {
            "order_id": str(order.id),
            "status": order.status.value,
            "tracking_active": False,
            "rider_lat": None,
            "rider_lng": None,
            "distance_remaining_km": None,
            "eta_mins": None,
            "routing_provider": None,
            "updated_at": None,
        }

    row = (
        await db.execute(
            select(DeliveryAssignment, DeliveryPartnerProfile)
            .join(DeliveryPartnerProfile, DeliveryAssignment.partner_id == DeliveryPartnerProfile.user_id)
            .where(
                DeliveryAssignment.order_id == order.id,
                DeliveryAssignment.delivered_at.is_(None),
                DeliveryAssignment.failed_at.is_(None),
            )
        )
    ).first()
    if not row:
        return {
            "order_id": str(order.id),
            "status": order.status.value,
            "tracking_active": False,
            "rider_lat": None,
            "rider_lng": None,
            "distance_remaining_km": None,
            "eta_mins": None,
            "routing_provider": None,
            "updated_at": None,
        }

    assignment, profile = row
    if user.role == UserRole.DELIVERY and assignment.partner_id != user.id:
        raise HTTPException(status_code=403, detail="Access denied")

    dest_lat: float | None = None
    dest_lng: float | None = None
    if order.status == OrderStatus.PARTNER_ASSIGNED:
        kitchen = (await db.execute(select(Kitchen).where(Kitchen.id == order.kitchen_id))).scalar_one()
        dest_lat = float(kitchen.latitude)
        dest_lng = float(kitchen.longitude)
    else:
        lat_raw = order.delivery_address_snapshot.get("lat")
        lng_raw = order.delivery_address_snapshot.get("lng")
        if lat_raw is not None and lng_raw is not None:
            dest_lat = float(lat_raw)
            dest_lng = float(lng_raw)

    distance_remaining_km: str | None = None
    eta_mins: int | None = None
    routing_provider: str | None = None
    if dest_lat is not None and dest_lng is not None:
        route = await get_routing_provider().compute_route(
            origin_lat=float(profile.current_lat),
            origin_lng=float(profile.current_lng),
            dest_lat=dest_lat,
            dest_lng=dest_lng,
        )
        distance_remaining_km = str(route.distance_km)
        eta_mins = route.duration_mins
        routing_provider = route.provider

    return {
        "order_id": str(order.id),
        "status": order.status.value,
        "tracking_active": True,
        "rider_lat": str(profile.current_lat),
        "rider_lng": str(profile.current_lng),
        "distance_remaining_km": distance_remaining_km,
        "eta_mins": eta_mins,
        "routing_provider": routing_provider,
        "updated_at": profile.updated_at.isoformat(),
    }


@router.get("/{order_id}/refunds", response_model=list[RefundOut])
async def list_order_refunds(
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
        raise HTTPException(status_code=403, detail="Access denied")

    linked_fid = (
        await db.execute(select(SubscriptionFulfilment.id).where(SubscriptionFulfilment.order_id == order.id))
    ).scalar_one_or_none()
    cond = Refund.order_id == order.id
    if linked_fid is not None:
        cond = cond | (Refund.fulfilment_id == linked_fid)

    rows = (await db.execute(select(Refund).where(cond).order_by(Refund.created_at.desc()))).scalars().all()
    return list(rows)


@router.post("/{order_id}/cancel", response_model=OrderOut)
async def customer_cancel_order(
    order_id: uuid.UUID,
    request: Request,
    customer: User = Depends(require_roles(UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
):
    order = await _load_order(db, order_id, for_update=True)
    if order.customer_id != customer.id:
        raise HTTPException(status_code=403, detail="Access denied")

    was_sent_to_kitchen = order.status == OrderStatus.WAITING_ACCEPTANCE
    customer_cancel_before_acceptance(order, utcnow())

    # Any in-flight UPI intent is no longer payable once the order is cancelled
    await expire_pending_payments(db, order_id=order.id)

    _, sub_refund_id = await reconcile_failed_subscription_order(
        db,
        order=order,
        target_status=FulfilmentStatus.CANCELLED,
        reason="Full refund — customer cancelled subscription meal before acceptance",
        issue_refund=True,
    )
    paid_refund_id: str | None = sub_refund_id
    if not paid_refund_id and order.payment_status == PaymentStatus.PAID:
        paid_refund_id = await create_capped_order_refund(
            db,
            order=order,
            reason="Full refund — customer cancelled paid order before kitchen acceptance",
        )
    db.add(
        OrderEvent(
            order_id=order.id,
            status=OrderStatus.CANCELLED,
            actor_id=customer.id,
            actor_role=customer.role.value,
            note="Cancelled by customer before kitchen acceptance"
            + (" (refund initiated)" if paid_refund_id else ""),
        )
    )
    notifs: list[Notification] = []
    if was_sent_to_kitchen:
        kitchen = (await db.execute(select(Kitchen).where(Kitchen.id == order.kitchen_id))).scalar_one()
        notifs.append(
            await create_notification(
                db,
                user_id=kitchen.owner_id,
                category=NotificationCategory.ORDER,
                title=f"Order {order.order_code} cancelled",
                body="Customer cancelled the order before kitchen acceptance.",
                entity_type="order",
                entity_id=str(order.id),
                is_transactional=True,
            )
        )
    await db.commit()
    if paid_refund_id:
        await request.app.state.arq.enqueue_job("process_refund", paid_refund_id)
    if notifs:
        await enqueue_push_deliveries(request.app.state.arq, notifs)
    return _serialize_order(await _load_order_full(db, order.id), customer.role)


@router.post("/{order_id}/kitchen/accept", response_model=OrderOut)
async def accept_order(
    order_id: uuid.UUID,
    request: Request,
    owner: User = Depends(require_roles(UserRole.KITCHEN)),
    db: AsyncSession = Depends(get_db),
):
    order = await _load_order(db, order_id, for_update=True)
    kitchen = await _assert_kitchen_owns_order(db, owner, order)
    _assert_kitchen_active_and_compliant(kitchen, "accept orders")

    cfg = await get_or_create_platform_config(db)

    try:
        already_paid = kitchen_accept(order, cfg, utcnow())
    except DomainRuleError as exc:
        if exc.code == "ACCEPTANCE_EXPIRED":
            await expire_pending_payments(db, order_id=order.id)
            is_sub_order, timeout_refund_id = await reconcile_failed_subscription_order(
                db,
                order=order,
                target_status=FulfilmentStatus.MISSED,
                reason="Auto-refund: kitchen did not accept subscription meal in time",
                issue_refund=True,
            )
            if not is_sub_order and order.payment_status == PaymentStatus.PAID:
                timeout_refund_id = await create_capped_order_refund(
                    db,
                    order=order,
                    reason="Auto-refund: kitchen did not accept paid order in time",
                )
            db.add(
                OrderEvent(
                    order_id=order.id,
                    status=OrderStatus.REJECTED,
                    actor_role="system",
                    note=exc.message + (" (full refund initiated)" if timeout_refund_id else ""),
                )
            )
            extra_notifs: list[Notification] = []
            extra_refund_ids: list[str] = [timeout_refund_id] if timeout_refund_id else []
            if not is_sub_order:
                await record_kitchen_incident(
                    db,
                    kitchen_id=order.kitchen_id,
                    order_id=order.id,
                    incident_type=KitchenIncidentType.ACCEPTANCE_TIMEOUT,
                    cfg=cfg,
                    out_notifications=extra_notifs,
                    out_refund_ids=extra_refund_ids,
                )
            exp_notif = await create_notification(
                db,
                user_id=order.customer_id,
                category=NotificationCategory.ORDER,
                title=f"Order {order.order_code} expired",
                body=(
                    "The kitchen did not respond within the acceptance window. "
                    + ("Full refund initiated." if timeout_refund_id else "No payment was taken.")
                ),
                entity_type="order",
                entity_id=str(order.id),
                is_transactional=True,
            )
            extra_notifs.append(exp_notif)
            await db.commit()
            for rid in extra_refund_ids:
                await request.app.state.arq.enqueue_job("process_refund", rid)
            await enqueue_push_deliveries(request.app.state.arq, extra_notifs)
        raise

    if already_paid:
        db.add(
            OrderEvent(
                order_id=order.id,
                status=OrderStatus.PAYMENT_CONFIRMED,
                actor_id=owner.id,
                actor_role=owner.role.value,
                note="Kitchen accepted paid order; unlocked for preparation",
            )
        )
        notif = await create_notification(
            db,
            user_id=order.customer_id,
            category=NotificationCategory.ORDER,
            title=f"Order {order.order_code} accepted",
            body="Kitchen accepted your order and can now begin preparation.",
            entity_type="order",
            entity_id=str(order.id),
            is_transactional=True,
        )
        await db.commit()
    else:
        db.add(
            OrderEvent(
                order_id=order.id,
                status=OrderStatus.PAYMENT_PENDING,
                actor_id=owner.id,
                actor_role=owner.role.value,
                note=f"Kitchen accepted; customer has {cfg.upi_payment_seconds}s to select COD or pay via UPI",
            )
        )
        notif = await create_notification(
            db,
            user_id=order.customer_id,
            category=NotificationCategory.ORDER,
            title=f"Order {order.order_code} accepted",
            body=f"Complete UPI payment or select COD within {cfg.upi_payment_seconds}s.",
            entity_type="order",
            entity_id=str(order.id),
            is_transactional=True,
        )
        await db.commit()
        await request.app.state.arq.enqueue_job(
            "expire_unpaid_order",
            str(order.id),
            _defer_by=timedelta(seconds=cfg.upi_payment_seconds),
        )

    await enqueue_push_deliveries(request.app.state.arq, [notif])
    return _serialize_order(await _load_order_full(db, order.id), owner.role)


@router.post("/{order_id}/kitchen/reject", response_model=OrderOut)
async def reject_order(
    order_id: uuid.UUID,
    body: KitchenRejectOrCancelRequest,
    request: Request,
    owner: User = Depends(require_roles(UserRole.KITCHEN)),
    db: AsyncSession = Depends(get_db),
):
    order = await _load_order(db, order_id, for_update=True)
    await _assert_kitchen_owns_order(db, owner, order)

    kitchen_reject(order, body.reason)
    await expire_pending_payments(db, order_id=order.id)
    _, sub_refund_id = await reconcile_failed_subscription_order(
        db,
        order=order,
        target_status=FulfilmentStatus.CANCELLED,
        reason=f"Kitchen rejected subscription meal: {body.reason}",
        issue_refund=True,
    )
    refund_id: str | None = sub_refund_id
    if not refund_id and order.payment_status == PaymentStatus.PAID:
        refund_id = await create_capped_order_refund(
            db,
            order=order,
            reason=f"Auto-refund: kitchen rejected paid order ({body.reason})",
        )
    db.add(
        OrderEvent(
            order_id=order.id,
            status=OrderStatus.REJECTED,
            actor_id=owner.id,
            actor_role=owner.role.value,
            note=f"Rejected by kitchen: {body.reason}"
            + (" (refund initiated)" if refund_id else ""),
        )
    )
    notif = await create_notification(
        db,
        user_id=order.customer_id,
        category=NotificationCategory.ORDER,
        title=f"Order {order.order_code} declined",
        body=f"Kitchen declined your order: {body.reason}"
        + (" Full refund initiated." if refund_id else ""),
        entity_type="order",
        entity_id=str(order.id),
        is_transactional=True,
    )
    await db.commit()
    if refund_id:
        await request.app.state.arq.enqueue_job("process_refund", refund_id)
    await enqueue_push_deliveries(request.app.state.arq, [notif])
    return _serialize_order(await _load_order_full(db, order.id), owner.role)


@router.post("/{order_id}/payment/select", response_model=PaymentSelectResponse)
async def select_payment_method(
    order_id: uuid.UUID,
    body: PaymentSelectRequest,
    request: Request,
    customer: User = Depends(require_roles(UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
):
    now = utcnow()
    notifs: list[Notification] = []

    if body.method == PaymentMethod.UPI:
        # Pre-check without FOR UPDATE so external gateway HTTP never holds a row lock
        preview = await _load_order(db, order_id, for_update=False)
        if preview.customer_id != customer.id:
            raise HTTPException(status_code=403, detail="Access denied")
        try:
            assert_payment_window_open(preview, now)
        except DomainRuleError as exc:
            if exc.code == "PAYMENT_WINDOW_EXPIRED":
                locked = await _load_order(db, order_id, for_update=True)
                try:
                    assert_payment_window_open(locked, utcnow())
                except DomainRuleError as inner_exc:
                    if inner_exc.code == "PAYMENT_WINDOW_EXPIRED":
                        await expire_pending_payments(db, order_id=locked.id)
                        db.add(
                            OrderEvent(
                                order_id=locked.id,
                                status=OrderStatus.CANCELLED,
                                actor_role="system",
                                note=inner_exc.message,
                            )
                        )
                        await db.commit()
                    raise
            raise

        try:
            intent = await get_payment_provider().create_upi_intent(
                reference_prefix="UPI_DEV",
                amount=preview.total_amount,
                receipt_id=preview.order_code,
                notes={"order_id": str(preview.id), "order_code": preview.order_code},
            )
        except ProviderError as exc:
            raise HTTPException(status_code=502, detail=f"Payment gateway unavailable: {exc.message}") from exc

        order = await _load_order(db, order_id, for_update=True)
        if order.customer_id != customer.id:
            raise HTTPException(status_code=403, detail="Access denied")
        now = utcnow()
        try:
            assert_payment_window_open(order, now)
        except DomainRuleError as exc:
            if exc.code == "PAYMENT_WINDOW_EXPIRED":
                await expire_pending_payments(db, order_id=order.id)
                db.add(
                    OrderEvent(
                        order_id=order.id,
                        status=OrderStatus.CANCELLED,
                        actor_role="system",
                        note=exc.message,
                    )
                )
                await db.commit()
            raise

        provider_ref = intent.provider_reference
        checkout_payload = intent.checkout_payload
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
        return PaymentSelectResponse(
            order=_serialize_order(await _load_order_full(db, order.id), customer.role),
            provider_reference=provider_ref,
            checkout_payload=checkout_payload,
        )

    order = await _load_order(db, order_id, for_update=True)
    if order.customer_id != customer.id:
        raise HTTPException(status_code=403, detail="Access denied")
    try:
        assert_payment_window_open(order, now)
    except DomainRuleError as exc:
        if exc.code == "PAYMENT_WINDOW_EXPIRED":
            await expire_pending_payments(db, order_id=order.id)
            db.add(OrderEvent(order_id=order.id, status=OrderStatus.CANCELLED, actor_role="system", note=exc.message))
            await db.commit()
        raise

    cfg = await get_or_create_platform_config(db)
    completed_count = (
        await db.execute(
            select(func.count(Order.id)).where(
                Order.customer_id == customer.id, Order.status == OrderStatus.DELIVERED
            )
        )
    ).scalar_one()
    validate_cod_eligibility(order, customer, completed_count, cfg, now)

    await expire_pending_payments(db, order_id=order.id)

    order.payment_method = PaymentMethod.COD
    order.payment_status = PaymentStatus.COD_SELECTED
    order.payment_deadline_at = None
    if order.accepted_at is None:
        order.status = OrderStatus.WAITING_ACCEPTANCE
        order.acceptance_deadline_at = now + timedelta(seconds=cfg.kitchen_accept_seconds)
        event_note = (
            f"Cash on Delivery confirmed; kitchen notified to accept within "
            f"{cfg.kitchen_accept_seconds}s"
        )
        kitchen_title = f"New order {order.order_code} (COD)"
        kitchen_body = (
            f"Customer confirmed Cash on Delivery. Accept within {cfg.kitchen_accept_seconds}s."
        )
    else:
        order.status = OrderStatus.PAYMENT_CONFIRMED
        event_note = "Cash on Delivery selected; kitchen unlocked to start preparation"
        kitchen_title = f"Order {order.order_code} confirmed (COD)"
        kitchen_body = "Customer selected Cash on Delivery. You may begin preparation."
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
            status=order.status,
            actor_id=customer.id,
            actor_role=customer.role.value,
            note=event_note,
        )
    )
    kitchen = (await db.execute(select(Kitchen).where(Kitchen.id == order.kitchen_id))).scalar_one()
    notifs.append(
        await create_notification(
            db,
            user_id=kitchen.owner_id,
            category=NotificationCategory.ORDER,
            title=kitchen_title,
            body=kitchen_body,
            entity_type="order",
            entity_id=str(order.id),
            is_transactional=True,
        )
    )
    enqueue_kitchen_timeout = order.status == OrderStatus.WAITING_ACCEPTANCE

    await db.commit()
    if enqueue_kitchen_timeout:
        await request.app.state.arq.enqueue_job(
            "expire_unaccepted_order",
            str(order.id),
            _defer_by=timedelta(seconds=cfg.kitchen_accept_seconds),
        )
    if notifs:
        await enqueue_push_deliveries(request.app.state.arq, notifs)
    return PaymentSelectResponse(
        order=_serialize_order(await _load_order_full(db, order.id), customer.role),
        provider_reference=None,
        checkout_payload=None,
    )


@router.post("/{order_id}/payment/dev-confirm", response_model=OrderOut)
async def dev_confirm_upi_payment(
    order_id: uuid.UUID,
    request: Request,
    customer: User = Depends(require_roles(UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
):
    """Development-only helper to simulate UPI gateway verification when PAYMENT_PROVIDER=dev."""
    if settings.app_env != "development" or settings.payment_provider != "dev":
        raise HTTPException(status_code=404, detail="Not available outside development mode")

    order = await _load_order(db, order_id, for_update=True)
    if order.customer_id != customer.id:
        raise HTTPException(status_code=403, detail="Access denied")

    now = utcnow()
    try:
        assert_payment_window_open(order, now)
    except DomainRuleError as exc:
        if exc.code == "PAYMENT_WINDOW_EXPIRED":
            await expire_pending_payments(db, order_id=order.id)
            db.add(OrderEvent(order_id=order.id, status=OrderStatus.CANCELLED, actor_role="system", note=exc.message))
            await db.commit()
        raise

    payment = (
        await db.execute(
            select(Payment)
            .where(
                Payment.order_id == order.id,
                Payment.method == PaymentMethod.UPI,
                Payment.status == PaymentStatus.PENDING,
            )
            .order_by(Payment.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if not payment:
        raise HTTPException(status_code=409, detail="No pending UPI payment found for this order")

    stale_pending = (
        await db.execute(
            select(Payment).where(
                Payment.order_id == order.id,
                Payment.status == PaymentStatus.PENDING,
                Payment.id != payment.id,
            )
        )
    ).scalars().all()
    for p in stale_pending:
        p.status = PaymentStatus.EXPIRED

    cfg = await get_or_create_platform_config(db)
    payment.status = PaymentStatus.PAID
    payment.verified_at = now
    order.payment_status = PaymentStatus.PAID
    order.payment_deadline_at = None
    kitchen = (await db.execute(select(Kitchen).where(Kitchen.id == order.kitchen_id))).scalar_one()

    if order.accepted_at is None:
        order.status = OrderStatus.WAITING_ACCEPTANCE
        order.acceptance_deadline_at = now + timedelta(seconds=cfg.kitchen_accept_seconds)
        enqueue_kitchen_timeout = True
        event_note = (
            f"UPI payment verified (ref: {payment.provider_reference}); "
            f"kitchen notified ({cfg.kitchen_accept_seconds}s window)"
        )
        cust_body = f"UPI payment of ₹{payment.amount} verified. Sent to kitchen for acceptance."
        kit_title = f"New paid order {order.order_code}"
        kit_body = f"UPI payment verified. Accept within {cfg.kitchen_accept_seconds}s."
    else:
        order.status = OrderStatus.PAYMENT_CONFIRMED
        enqueue_kitchen_timeout = False
        event_note = f"UPI payment verified (ref: {payment.provider_reference})"
        cust_body = f"UPI payment of ₹{payment.amount} verified. Kitchen can now begin preparation."
        kit_title = f"Payment verified for {order.order_code}"
        kit_body = "UPI payment confirmed. You may begin preparing the meal."

    db.add(
        OrderEvent(
            order_id=order.id,
            status=order.status,
            actor_role="payment_gateway",
            note=event_note,
        )
    )
    notifs = [
        await create_notification(
            db,
            user_id=order.customer_id,
            category=NotificationCategory.PAYMENT,
            title=f"Payment confirmed for {order.order_code}",
            body=cust_body,
            entity_type="order",
            entity_id=str(order.id),
            is_transactional=True,
        ),
        await create_notification(
            db,
            user_id=kitchen.owner_id,
            category=NotificationCategory.ORDER,
            title=kit_title,
            body=kit_body,
            entity_type="order",
            entity_id=str(order.id),
            is_transactional=True,
        ),
    ]
    await db.commit()
    if enqueue_kitchen_timeout:
        await request.app.state.arq.enqueue_job(
            "expire_unaccepted_order",
            str(order.id),
            _defer_by=timedelta(seconds=cfg.kitchen_accept_seconds),
        )
    await enqueue_push_deliveries(request.app.state.arq, notifs)
    return _serialize_order(await _load_order_full(db, order.id), customer.role)


@router.post("/{order_id}/kitchen/prepare", response_model=OrderOut)
async def start_preparing(
    order_id: uuid.UUID,
    request: Request,
    owner: User = Depends(require_roles(UserRole.KITCHEN)),
    db: AsyncSession = Depends(get_db),
):
    order = await _load_order(db, order_id, for_update=True)
    kitchen = await _assert_kitchen_owns_order(db, owner, order)
    _assert_kitchen_active_and_compliant(kitchen, "start preparing orders")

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
    notif = await create_notification(
        db,
        user_id=order.customer_id,
        category=NotificationCategory.ORDER,
        title=f"Order {order.order_code} is being prepared",
        body=f"Estimated preparation time: {order.prep_estimate_mins} mins.",
        entity_type="order",
        entity_id=str(order.id),
        is_transactional=True,
    )
    await db.commit()
    await enqueue_push_deliveries(request.app.state.arq, [notif])
    return _serialize_order(await _load_order_full(db, order.id), owner.role)


@router.post("/{order_id}/kitchen/delay", response_model=OrderOut)
async def report_prep_delay(
    order_id: uuid.UUID,
    body: KitchenDelayRequest,
    request: Request,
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
    notif = await create_notification(
        db,
        user_id=order.customer_id,
        category=NotificationCategory.ORDER,
        title=f"Preparation delay on {order.order_code}",
        body=f"Revised prep time: {body.revised_prep_mins} mins — {body.delay_note}",
        entity_type="order",
        entity_id=str(order.id),
        is_transactional=True,
    )
    await db.commit()
    await enqueue_push_deliveries(request.app.state.arq, [notif])
    return _serialize_order(await _load_order_full(db, order.id), owner.role)


@router.post("/{order_id}/kitchen/ready", response_model=OrderOut)
async def mark_ready_for_pickup(
    order_id: uuid.UUID,
    request: Request,
    owner: User = Depends(require_roles(UserRole.KITCHEN)),
    db: AsyncSession = Depends(get_db),
):
    order = await _load_order(db, order_id, for_update=True)
    kitchen = await _assert_kitchen_owns_order(db, owner, order)
    _assert_kitchen_active_and_compliant(kitchen, "mark orders ready for pickup")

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
    return _serialize_order(await _load_order_full(db, order.id), owner.role)


@router.post("/{order_id}/kitchen/cancel", response_model=OrderOut)
async def kitchen_cancel_after_accept(
    order_id: uuid.UUID,
    body: KitchenRejectOrCancelRequest,
    request: Request,
    owner: User = Depends(require_roles(UserRole.KITCHEN)),
    db: AsyncSession = Depends(get_db),
):
    order = await _load_order(db, order_id, for_update=True)
    await _assert_kitchen_owns_order(db, owner, order)

    needs_refund = kitchen_cancel_post_acceptance(order, body.reason)
    is_sub_order, refund_id = await reconcile_failed_subscription_order(
        db,
        order=order,
        target_status=FulfilmentStatus.CANCELLED,
        reason=f"Full refund — kitchen cancelled subscription meal: {body.reason}",
        issue_refund=True,
    )

    if not is_sub_order:
        if needs_refund:
            refund_id = await create_capped_order_refund(
                db,
                order=order,
                reason=f"Full refund — kitchen cancelled after acceptance: {body.reason}",
            )
        else:
            await expire_pending_payments(db, order_id=order.id)

    refund_initiated = refund_id is not None
    db.add(
        OrderEvent(
            order_id=order.id,
            status=OrderStatus.CANCELLED,
            actor_id=owner.id,
            actor_role=owner.role.value,
            note=f"Cancelled by kitchen after acceptance: {body.reason}"
            + (" (full refund initiated)" if refund_initiated else ""),
        )
    )
    cfg = await get_or_create_platform_config(db)
    notifs: list[Notification] = []
    refund_ids: list[str] = [refund_id] if refund_id else []
    await record_kitchen_incident(
        db,
        kitchen_id=order.kitchen_id,
        order_id=order.id,
        incident_type=KitchenIncidentType.POST_ACCEPTANCE_CANCEL,
        cfg=cfg,
        out_notifications=notifs,
        out_refund_ids=refund_ids,
    )
    notifs.append(
        await create_notification(
            db,
            user_id=order.customer_id,
            category=NotificationCategory.ORDER,
            title=f"Order {order.order_code} cancelled by kitchen",
            body=f"{body.reason}." + (" Full refund initiated." if refund_initiated else ""),
            entity_type="order",
            entity_id=str(order.id),
            is_transactional=True,
        )
    )
    await db.commit()

    for rid in refund_ids:
        await request.app.state.arq.enqueue_job("process_refund", rid)
    await enqueue_push_deliveries(request.app.state.arq, notifs)

    return _serialize_order(await _load_order_full(db, order.id), owner.role)