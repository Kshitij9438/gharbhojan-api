import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.database import get_db
from app.core.idempotency import claim_idempotency_key, complete_idempotency_record
from app.core.security import require_roles
from app.domain.config import get_or_create_platform_config
from app.domain.geo import WEEKDAY_NAMES, haversine_km, is_fssai_valid, ist_today
from app.domain.notifications import create_notification, enqueue_push_deliveries
from app.domain.order_machine import DomainRuleError
from app.domain.subscriptions import (
    cancel_subscription_and_queue_refunds,
    materialize_fulfilment_order,
    maybe_complete_subscription,
    remaining_refundable_amount,
    remaining_target_refundable_amount,
)
from app.integrations import ProviderError, get_payment_provider
from app.models import (
    CustomerAddress,
    CustomerSubscription,
    FulfilmentStatus,
    Kitchen,
    KitchenApplicationStatus,
    Locality,
    NotificationCategory,
    Order,
    OrderStatus,
    Payment,
    PaymentMethod,
    PaymentStatus,
    Refund,
    SubscriptionFulfilment,
    SubscriptionPaymentOption,
    SubscriptionPlan,
    SubscriptionPlanType,
    SubscriptionStatus,
    User,
    UserRole,
)
from app.schemas.slice2 import OrderOut, RefundOut
from app.schemas.slice4 import (
    CustomerSubscriptionOut,
    FulfilmentOut,
    FulfilmentPaymentRequest,
    FulfilmentPaymentResponse,
    KitchenFulfilmentItemOut,
    SubscribeRequest,
    SubscriptionPlanCreate,
    SubscriptionPlanOut,
    SubscriptionPlanUpdate,
)

router = APIRouter(prefix="/subscriptions", tags=["subscriptions"])


def _serialize_sub(
    sub: CustomerSubscription,
    *,
    payment_reference: str | None = None,
    checkout_payload: dict[str, Any] | None = None,
    refund_initiated: bool = False,
) -> CustomerSubscriptionOut:
    remaining = sum(
        1 for f in sub.fulfilments if f.status in (FulfilmentStatus.SCHEDULED, FulfilmentStatus.PAUSED)
    )
    served = sum(1 for f in sub.fulfilments if f.status == FulfilmentStatus.DELIVERED)
    skipped = sum(1 for f in sub.fulfilments if f.status == FulfilmentStatus.SKIPPED)
    missed = sum(1 for f in sub.fulfilments if f.status == FulfilmentStatus.MISSED)
    return CustomerSubscriptionOut(
        id=sub.id,
        kitchen_id=sub.kitchen_id,
        plan_id=sub.plan_id,
        plan_title_snapshot=sub.plan_title_snapshot,
        plan_type=sub.plan_type,
        payment_option=sub.payment_option,
        is_veg_snapshot=sub.is_veg_snapshot,
        price_snapshot=sub.price_snapshot,
        per_meal_price_snapshot=sub.per_meal_price_snapshot,
        start_date=sub.start_date,
        status=sub.status,
        payment_deadline_at=sub.payment_deadline_at,
        paused_at=sub.paused_at,
        remaining_meals=remaining,
        served_meals=served,
        skipped_meals=skipped,
        missed_meals=missed,
        payment_reference=payment_reference,
        checkout_payload=checkout_payload,
        refund_initiated=refund_initiated,
        fulfilments=[FulfilmentOut.model_validate(f) for f in sub.fulfilments],
    )


async def _load_sub(db: AsyncSession, sub_id: uuid.UUID, customer_id: uuid.UUID) -> CustomerSubscription:
    sub = (
        await db.execute(
            select(CustomerSubscription)
            .where(CustomerSubscription.id == sub_id, CustomerSubscription.customer_id == customer_id)
            .options(selectinload(CustomerSubscription.fulfilments))
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if not sub:
        raise HTTPException(status_code=404, detail="Subscription not found")
    return sub


@router.post("/plans", response_model=SubscriptionPlanOut, status_code=status.HTTP_201_CREATED)
async def create_subscription_plan(
    body: SubscriptionPlanCreate,
    owner: User = Depends(require_roles(UserRole.KITCHEN)),
    db: AsyncSession = Depends(get_db),
):
    kitchen = (await db.execute(select(Kitchen).where(Kitchen.owner_id == owner.id))).scalar_one_or_none()
    if not kitchen or kitchen.application_status != KitchenApplicationStatus.APPROVED or not kitchen.is_active:
        raise HTTPException(status_code=403, detail="Approved active kitchen required to publish meal plans")
    if not is_fssai_valid(kitchen.fssai_valid_until):
        raise HTTPException(status_code=403, detail="Kitchen FSSAI licence has expired")

    kitchen_slots = set(kitchen.meal_slots or [])
    invalid_slots = [s for s in body.slots if s not in kitchen_slots]
    if invalid_slots:
        raise HTTPException(
            status_code=422,
            detail=f"Plan slots {invalid_slots} are not supported by kitchen meal_slots {kitchen.meal_slots}",
        )
    kitchen_days = set(kitchen.operating_days or [])
    invalid_days = [d for d in body.eligible_days if d not in kitchen_days]
    if invalid_days:
        raise HTTPException(
            status_code=422,
            detail=f"Plan eligible_days {invalid_days} are outside kitchen operating_days {kitchen.operating_days}",
        )

    total_meals = body.duration_days * len(body.slots)
    plan = SubscriptionPlan(
        kitchen_id=kitchen.id,
        total_meals=total_meals,
        **body.model_dump(),
    )
    db.add(plan)
    await db.commit()
    await db.refresh(plan)
    return plan


@router.get("/plans", response_model=list[SubscriptionPlanOut])
async def list_plans(
    kitchen_id: uuid.UUID | None = None,
    db: AsyncSession = Depends(get_db),
):
    stmt = (
        select(SubscriptionPlan, Kitchen)
        .join(Kitchen, SubscriptionPlan.kitchen_id == Kitchen.id)
        .where(
            SubscriptionPlan.is_active.is_(True),
            Kitchen.application_status == KitchenApplicationStatus.APPROVED,
            Kitchen.is_active.is_(True),
        )
    )
    if kitchen_id:
        stmt = stmt.where(SubscriptionPlan.kitchen_id == kitchen_id)
    rows = (await db.execute(stmt)).all()
    return [plan for plan, kitchen in rows if is_fssai_valid(kitchen.fssai_valid_until)]


@router.get("/kitchen/fulfilments", response_model=list[KitchenFulfilmentItemOut])
async def list_kitchen_fulfilments(
    scheduled_date: date | None = None,
    status_filter: FulfilmentStatus | None = Query(default=None, alias="status"),
    owner: User = Depends(require_roles(UserRole.KITCHEN)),
    db: AsyncSession = Depends(get_db),
):
    """INT-004: List scheduled subscription meals for this kitchen (defaults to today IST)."""
    kitchen = (await db.execute(select(Kitchen).where(Kitchen.owner_id == owner.id))).scalar_one_or_none()
    if not kitchen:
        raise HTTPException(status_code=404, detail="Kitchen not found")

    target_date = scheduled_date or ist_today()
    stmt = (
        select(SubscriptionFulfilment, CustomerSubscription, User)
        .join(CustomerSubscription, SubscriptionFulfilment.subscription_id == CustomerSubscription.id)
        .join(User, CustomerSubscription.customer_id == User.id)
        .where(
            SubscriptionFulfilment.kitchen_id == kitchen.id,
            SubscriptionFulfilment.scheduled_date == target_date,
        )
        .order_by(SubscriptionFulfilment.meal_slot.asc(), SubscriptionFulfilment.created_at.asc())
    )
    if status_filter is not None:
        stmt = stmt.where(SubscriptionFulfilment.status == status_filter)

    today_ist = ist_today()
    kitchen_eligible = (
        kitchen.application_status == KitchenApplicationStatus.APPROVED
        and kitchen.is_active
        and kitchen.is_open
        and is_fssai_valid(kitchen.fssai_valid_until)
    )
    rows = (await db.execute(stmt)).all()
    out: list[KitchenFulfilmentItemOut] = []
    for f, sub, customer in rows:
        paid_ready = (
            sub.payment_option == SubscriptionPaymentOption.FULL_PLAN
            or f.payment_status in (PaymentStatus.PAID, PaymentStatus.COD_SELECTED)
        )
        can_dispatch = (
            kitchen_eligible
            and f.status == FulfilmentStatus.SCHEDULED
            and f.order_id is None
            and f.scheduled_date == today_ist
            and sub.status == SubscriptionStatus.ACTIVE
            and paid_ready
        )
        out.append(
            KitchenFulfilmentItemOut(
                fulfilment_id=f.id,
                subscription_id=sub.id,
                plan_title=sub.plan_title_snapshot,
                customer_name=customer.full_name,
                delivery_area=sub.address_snapshot.get("area", ""),
                scheduled_date=f.scheduled_date,
                meal_slot=f.meal_slot,
                status=f.status,
                payment_option=sub.payment_option,
                payment_method=f.payment_method,
                payment_status=f.payment_status,
                order_id=f.order_id,
                can_dispatch=can_dispatch,
            )
        )
    return out


@router.post("", response_model=CustomerSubscriptionOut, status_code=status.HTTP_201_CREATED)
async def subscribe_to_plan(
    body: SubscribeRequest,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    customer: User = Depends(require_roles(UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
):
    idem = await claim_idempotency_key(
        db,
        user_id=customer.id,
        endpoint="POST /api/v1/subscriptions",
        raw_key=idempotency_key,
        body=body,
    )
    if idem.replay_response is not None:
        return idem.replay_response

    plan = (
        await db.execute(
            select(SubscriptionPlan)
            .where(SubscriptionPlan.id == body.plan_id, SubscriptionPlan.is_active.is_(True))
            .with_for_update()
        )
    ).scalar_one_or_none()
    if not plan:
        raise HTTPException(status_code=404, detail="Subscription plan not found")

    row = (
        await db.execute(
            select(Kitchen, Locality)
            .join(Locality, Kitchen.locality_id == Locality.id)
            .where(Kitchen.id == plan.kitchen_id)
        )
    ).first()
    if not row:
        raise HTTPException(status_code=404, detail="Kitchen not found")
    kitchen, locality = row

    if kitchen.application_status != KitchenApplicationStatus.APPROVED or not kitchen.is_active or not locality.is_active:
        raise HTTPException(status_code=400, detail="Kitchen is not currently accepting subscriptions")
    if not is_fssai_valid(kitchen.fssai_valid_until):
        raise HTTPException(status_code=400, detail="Kitchen FSSAI licence has expired")

    now = datetime.now(UTC)
    active_subs = (
        await db.execute(
            select(func.count(CustomerSubscription.id)).where(
                CustomerSubscription.plan_id == plan.id,
                CustomerSubscription.status.in_(
                    [SubscriptionStatus.ACTIVE, SubscriptionStatus.PENDING_PAYMENT, SubscriptionStatus.PAUSED]
                ),
            )
        )
    ).scalar_one()
    if active_subs >= plan.capacity:
        raise HTTPException(status_code=409, detail="Subscription plan has reached capacity")

    addr = (
        await db.execute(
            select(CustomerAddress).where(
                CustomerAddress.id == body.address_id, CustomerAddress.user_id == customer.id
            )
        )
    ).scalar_one_or_none()
    if not addr or addr.latitude is None or addr.longitude is None:
        raise HTTPException(status_code=400, detail="Valid customer address with coordinates is required")

    dist = haversine_km(float(addr.latitude), float(addr.longitude), float(kitchen.latitude), float(kitchen.longitude))
    if dist > float(locality.service_radius_km):
        raise HTTPException(status_code=400, detail="Delivery address is outside this kitchen's serviceable area")

    today_ist = ist_today()
    start = body.start_date or (today_ist + timedelta(days=1))
    if start < today_ist:
        raise HTTPException(status_code=422, detail="Subscription start_date cannot be in the past")

    eligible_set = set(plan.eligible_days)
    if (
        plan.plan_type == SubscriptionPlanType.DAILY
        and body.start_date is not None
        and WEEKDAY_NAMES[start.weekday()] not in eligible_set
    ):
        raise HTTPException(
            status_code=422,
            detail=f"Requested start_date ({WEEKDAY_NAMES[start.weekday()]}) is not in eligible_days {plan.eligible_days}",
        )

    fulfilments: list[SubscriptionFulfilment] = []
    serving_days_added = 0
    cursor = start
    while serving_days_added < plan.duration_days:
        if WEEKDAY_NAMES[cursor.weekday()] in eligible_set:
            for slot in plan.slots:
                fulfilments.append(
                    SubscriptionFulfilment(
                        kitchen_id=plan.kitchen_id,
                        scheduled_date=cursor,
                        meal_slot=slot,
                        status=FulfilmentStatus.SCHEDULED,
                        payment_status=PaymentStatus.UNSELECTED,
                    )
                )
            serving_days_added += 1
        cursor += timedelta(days=1)

    cfg = await get_or_create_platform_config(db)
    is_full_plan = body.payment_option == SubscriptionPaymentOption.FULL_PLAN
    initial_status = SubscriptionStatus.PENDING_PAYMENT if is_full_plan else SubscriptionStatus.ACTIVE
    payment_deadline = (now + timedelta(seconds=cfg.upi_payment_seconds)) if is_full_plan else None

    sub = CustomerSubscription(
        customer_id=customer.id,
        kitchen_id=plan.kitchen_id,
        plan_id=plan.id,
        plan_title_snapshot=plan.title,
        plan_type=plan.plan_type,
        payment_option=body.payment_option,
        is_veg_snapshot=plan.is_veg,
        address_snapshot={
            "label": addr.label,
            "line1": addr.line1,
            "landmark": addr.landmark,
            "area": addr.area,
            "city": addr.city,
            "pincode": addr.pincode,
            "lat": str(addr.latitude),
            "lng": str(addr.longitude),
        },
        price_snapshot=plan.price,
        per_meal_price_snapshot=plan.per_meal_price,
        start_date=fulfilments[0].scheduled_date,
        status=initial_status,
        payment_deadline_at=payment_deadline,
        fulfilments=fulfilments,
    )
    db.add(sub)
    await db.flush()

    payment_ref: str | None = None
    checkout_payload: dict[str, Any] | None = None
    if is_full_plan:
        try:
            intent = await get_payment_provider().create_upi_intent(
                reference_prefix="UPI_SUB",
                amount=plan.price,
                receipt_id=str(sub.id)[:24],
                notes={"subscription_id": str(sub.id), "plan_id": str(plan.id)},
            )
        except ProviderError as exc:
            await db.rollback()
            raise HTTPException(status_code=502, detail=f"Payment gateway unavailable: {exc.message}") from exc

        payment_ref = intent.provider_reference
        checkout_payload = intent.checkout_payload
        db.add(
            Payment(
                subscription_id=sub.id,
                method=PaymentMethod.UPI,
                amount=plan.price,
                status=PaymentStatus.PENDING,
                provider_reference=payment_ref,
            )
        )

    loaded = await _load_sub(db, sub.id, customer.id)
    serialized = _serialize_sub(loaded, payment_reference=payment_ref, checkout_payload=checkout_payload)
    complete_idempotency_record(
        idem.record,
        status_code=status.HTTP_201_CREATED,
        response_body=serialized.model_dump(mode="json"),
    )
    await db.commit()

    if is_full_plan:
        await request.app.state.arq.enqueue_job(
            "expire_unpaid_subscription",
            str(sub.id),
            _defer_by=timedelta(seconds=cfg.upi_payment_seconds),
        )

    return serialized


@router.post("/{sub_id}/payment/retry", response_model=CustomerSubscriptionOut)
async def retry_subscription_payment(
    sub_id: uuid.UUID,
    customer: User = Depends(require_roles(UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
):
    now = datetime.now(UTC)
    sub = (
        await db.execute(
            select(CustomerSubscription)
            .where(CustomerSubscription.id == sub_id, CustomerSubscription.customer_id == customer.id)
            .options(selectinload(CustomerSubscription.fulfilments))
            .with_for_update()
        )
    ).scalar_one_or_none()
    if not sub:
        raise HTTPException(status_code=404, detail="Subscription not found")
    if sub.status != SubscriptionStatus.PENDING_PAYMENT:
        raise HTTPException(status_code=409, detail=f"Subscription is in state '{sub.status.value}', not pending_payment")
    if sub.payment_deadline_at and now > sub.payment_deadline_at:
        sub.status = SubscriptionStatus.EXPIRED
        for f in sub.fulfilments:
            if f.status == FulfilmentStatus.SCHEDULED:
                f.status = FulfilmentStatus.CANCELLED
        await db.commit()
        raise HTTPException(status_code=409, detail="Subscription payment window has expired")

    prior_pending = (
        await db.execute(
            select(Payment).where(
                Payment.subscription_id == sub.id,
                Payment.status == PaymentStatus.PENDING,
            )
        )
    ).scalars().all()
    for p in prior_pending:
        p.status = PaymentStatus.EXPIRED

    try:
        intent = await get_payment_provider().create_upi_intent(
            reference_prefix="UPI_SUB",
            amount=sub.price_snapshot,
            receipt_id=str(sub.id)[:24],
            notes={"subscription_id": str(sub.id), "retry": "true"},
        )
    except ProviderError as exc:
        await db.rollback()
        raise HTTPException(status_code=502, detail=f"Payment gateway unavailable: {exc.message}") from exc

    db.add(
        Payment(
            subscription_id=sub.id,
            method=PaymentMethod.UPI,
            amount=sub.price_snapshot,
            status=PaymentStatus.PENDING,
            provider_reference=intent.provider_reference,
        )
    )
    await db.commit()
    return _serialize_sub(
        await _load_sub(db, sub.id, customer.id),
        payment_reference=intent.provider_reference,
        checkout_payload=intent.checkout_payload,
    )


@router.get("/mine", response_model=list[CustomerSubscriptionOut])
async def list_my_subscriptions(
    customer: User = Depends(require_roles(UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
):
    rows = (
        await db.execute(
            select(CustomerSubscription)
            .where(CustomerSubscription.customer_id == customer.id)
            .options(selectinload(CustomerSubscription.fulfilments))
            .order_by(CustomerSubscription.created_at.desc())
        )
    ).scalars().all()

    sub_ids = [s.id for s in rows]
    pending_ref_map: dict[uuid.UUID, str] = {}
    if sub_ids:
        pending_payments = (
            await db.execute(
                select(Payment)
                .where(
                    Payment.subscription_id.in_(sub_ids),
                    Payment.status == PaymentStatus.PENDING,
                )
                .order_by(Payment.created_at.desc())
            )
        ).scalars().all()
        for p in pending_payments:
            if p.subscription_id and p.subscription_id not in pending_ref_map and p.provider_reference:
                pending_ref_map[p.subscription_id] = p.provider_reference

    return [_serialize_sub(s, payment_reference=pending_ref_map.get(s.id)) for s in rows]


@router.post("/{sub_id}/fulfilments/{fulfilment_id}/pay", response_model=FulfilmentPaymentResponse)
async def pay_per_meal_fulfilment(
    sub_id: uuid.UUID,
    fulfilment_id: uuid.UUID,
    body: FulfilmentPaymentRequest,
    request: Request,
    customer: User = Depends(require_roles(UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
):
    """FR-053: Select UPI (with server-side expiry deadline) or COD for a per-meal fulfilment."""
    sub = (
        await db.execute(
            select(CustomerSubscription)
            .where(CustomerSubscription.id == sub_id, CustomerSubscription.customer_id == customer.id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if not sub:
        raise HTTPException(status_code=404, detail="Subscription not found")
    if sub.payment_option != SubscriptionPaymentOption.PER_MEAL:
        raise HTTPException(status_code=400, detail="Per-meal payment applies only to per_meal subscriptions")
    if sub.status != SubscriptionStatus.ACTIVE:
        raise HTTPException(status_code=409, detail=f"Subscription must be active (current: '{sub.status.value}')")

    fulfilment = (
        await db.execute(
            select(SubscriptionFulfilment)
            .where(
                SubscriptionFulfilment.id == fulfilment_id,
                SubscriptionFulfilment.subscription_id == sub.id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if not fulfilment:
        raise HTTPException(status_code=404, detail="Fulfilment not found")
    if fulfilment.status != FulfilmentStatus.SCHEDULED:
        raise HTTPException(status_code=409, detail=f"Cannot pay for fulfilment in state '{fulfilment.status.value}'")
    if fulfilment.scheduled_date < ist_today():
        raise HTTPException(status_code=409, detail="Cannot pay for a past-dated fulfilment")
    if fulfilment.payment_status in (PaymentStatus.PAID, PaymentStatus.COD_SELECTED):
        raise HTTPException(status_code=409, detail="Payment already confirmed for this meal")

    now = datetime.now(UTC)
    cfg = await get_or_create_platform_config(db)
    provider_ref: str | None = None
    checkout_payload: dict[str, Any] | None = None

    if body.method == PaymentMethod.COD:
        if sub.per_meal_price_snapshot > cfg.max_cod_amount:
            raise DomainRuleError(
                "COD_LIMIT_EXCEEDED",
                f"COD is not available above ₹{cfg.max_cod_amount}. Please pay via UPI.",
                status_code=400,
            )
        completed_count = (
            await db.execute(
                select(func.count(Order.id)).where(
                    Order.customer_id == customer.id, Order.status == OrderStatus.DELIVERED
                )
            )
        ).scalar_one()
        if cfg.cod_require_prepaid_first_order and completed_count == 0:
            raise DomainRuleError("COD_NEW_CUSTOMER_BLOCKED", "First order must be prepaid via UPI.", status_code=400)
        if customer.cod_suspended_until and customer.cod_suspended_until > now:
            raise DomainRuleError("COD_SUSPENDED", "COD is temporarily unavailable.", status_code=400)

        prior_upi = (
            await db.execute(
                select(Payment).where(
                    Payment.fulfilment_id == fulfilment.id,
                    Payment.method == PaymentMethod.UPI,
                    Payment.status == PaymentStatus.PENDING,
                )
            )
        ).scalars().all()
        for p in prior_upi:
            p.status = PaymentStatus.EXPIRED

        fulfilment.payment_method = PaymentMethod.COD
        fulfilment.payment_status = PaymentStatus.COD_SELECTED
        fulfilment.payment_deadline_at = None
        db.add(
            Payment(
                fulfilment_id=fulfilment.id,
                method=PaymentMethod.COD,
                amount=sub.per_meal_price_snapshot,
                status=PaymentStatus.COD_SELECTED,
            )
        )
    else:
        prior_upi = (
            await db.execute(
                select(Payment).where(
                    Payment.fulfilment_id == fulfilment.id,
                    Payment.method == PaymentMethod.UPI,
                    Payment.status == PaymentStatus.PENDING,
                )
            )
        ).scalars().all()
        for p in prior_upi:
            p.status = PaymentStatus.EXPIRED

        try:
            intent = await get_payment_provider().create_upi_intent(
                reference_prefix="UPI_MEAL",
                amount=sub.per_meal_price_snapshot,
                receipt_id=str(fulfilment.id)[:24],
                notes={"subscription_id": str(sub.id), "fulfilment_id": str(fulfilment.id)},
            )
        except ProviderError as exc:
            await db.rollback()
            raise HTTPException(status_code=502, detail=f"Payment gateway unavailable: {exc.message}") from exc

        provider_ref = intent.provider_reference
        checkout_payload = intent.checkout_payload
        fulfilment.payment_method = PaymentMethod.UPI
        fulfilment.payment_status = PaymentStatus.PENDING
        fulfilment.payment_deadline_at = now + timedelta(seconds=cfg.upi_payment_seconds)
        db.add(
            Payment(
                fulfilment_id=fulfilment.id,
                method=PaymentMethod.UPI,
                amount=sub.per_meal_price_snapshot,
                status=PaymentStatus.PENDING,
                provider_reference=provider_ref,
            )
        )

    await db.commit()
    if body.method == PaymentMethod.UPI:
        await request.app.state.arq.enqueue_job(
            "expire_unpaid_fulfilment",
            str(fulfilment.id),
            _defer_by=timedelta(seconds=cfg.upi_payment_seconds),
        )
    await db.refresh(fulfilment)
    return FulfilmentPaymentResponse(
        fulfilment=FulfilmentOut.model_validate(fulfilment),
        provider_reference=provider_ref,
        checkout_payload=checkout_payload,
    )


@router.post("/fulfilments/{fulfilment_id}/dispatch", response_model=OrderOut, status_code=status.HTTP_201_CREATED)
async def dispatch_fulfilment_order(
    fulfilment_id: uuid.UUID,
    request: Request,
    owner: User = Depends(require_roles(UserRole.KITCHEN)),
    db: AsyncSession = Depends(get_db),
):
    """
    Materialize today's paid subscription meal into a real Order after verifying kitchen approval,
    active/open state, and FSSAI validity. (Slot-window timing governs automatic cron dispatch.)
    """
    kitchen = (await db.execute(select(Kitchen).where(Kitchen.owner_id == owner.id))).scalar_one_or_none()
    if not kitchen:
        raise HTTPException(status_code=404, detail="Kitchen not found")

    if kitchen.application_status != KitchenApplicationStatus.APPROVED or not kitchen.is_active:
        raise HTTPException(status_code=403, detail="Kitchen must be approved and active to dispatch meals")
    if not is_fssai_valid(kitchen.fssai_valid_until):
        raise HTTPException(status_code=403, detail="Kitchen FSSAI licence is missing or expired")
    if not kitchen.is_open:
        raise HTTPException(
            status_code=409,
            detail="Kitchen is currently closed and cannot dispatch subscription meals",
        )

    sub_id = (
        await db.execute(
            select(SubscriptionFulfilment.subscription_id).where(
                SubscriptionFulfilment.id == fulfilment_id,
                SubscriptionFulfilment.kitchen_id == kitchen.id,
            )
        )
    ).scalar_one_or_none()
    if sub_id is None:
        raise HTTPException(status_code=404, detail="Subscription fulfilment not found")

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
            .where(
                SubscriptionFulfilment.id == fulfilment_id,
                SubscriptionFulfilment.kitchen_id == kitchen.id,
            )
            .with_for_update()
        )
    ).scalar_one()

    if fulfilment.status != FulfilmentStatus.SCHEDULED:
        raise HTTPException(status_code=409, detail=f"Cannot dispatch fulfilment in state '{fulfilment.status.value}'")
    if fulfilment.order_id is not None:
        raise HTTPException(status_code=409, detail="Order already dispatched for this fulfilment")

    today_ist = ist_today()
    if fulfilment.scheduled_date != today_ist:
        raise HTTPException(
            status_code=409,
            detail=f"Fulfilment scheduled for {fulfilment.scheduled_date.isoformat()} can only be dispatched on that IST date",
        )
    if sub.status != SubscriptionStatus.ACTIVE:
        raise HTTPException(status_code=409, detail=f"Subscription is not active ('{sub.status.value}')")
    if sub.payment_option == SubscriptionPaymentOption.PER_MEAL and fulfilment.payment_status not in (
        PaymentStatus.PAID,
        PaymentStatus.COD_SELECTED,
    ):
        raise HTTPException(
            status_code=409,
            detail="Per-meal fulfilment cannot be dispatched until UPI is verified or COD is selected",
        )

    cfg = await get_or_create_platform_config(db)
    order, notifs = await materialize_fulfilment_order(
        db,
        fulfilment=fulfilment,
        sub=sub,
        kitchen=kitchen,
        cfg=cfg,
        actor=owner,
    )
    await db.commit()

    if not cfg.subscription_auto_confirm:
        await request.app.state.arq.enqueue_job(
            "expire_unaccepted_order",
            str(order.id),
            _defer_by=timedelta(seconds=cfg.kitchen_accept_seconds),
        )
    await enqueue_push_deliveries(request.app.state.arq, notifs)

    loaded_order = (
        await db.execute(
            select(Order)
            .where(Order.id == order.id)
            .options(selectinload(Order.items), selectinload(Order.events))
        )
    ).scalar_one()
    out = OrderOut.model_validate(loaded_order)
    snap = dict(sub.address_snapshot)
    out.delivery_address_snapshot = {
        "area": snap.get("area"),
        "city": snap.get("city"),
        "pincode": snap.get("pincode"),
    }
    return out


@router.get("/{sub_id}/refunds", response_model=list[RefundOut])
async def list_subscription_refunds(
    sub_id: uuid.UUID,
    customer: User = Depends(require_roles(UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
):
    sub = await _load_sub(db, sub_id, customer.id)
    fulfilment_ids = [f.id for f in sub.fulfilments]
    rows = (
        await db.execute(
            select(Refund)
            .where(
                (Refund.subscription_id == sub_id)
                | (Refund.fulfilment_id.in_(fulfilment_ids) if fulfilment_ids else False)
            )
            .order_by(Refund.created_at.desc())
        )
    ).scalars().all()
    return list(rows)


@router.post("/{sub_id}/pause-toggle", response_model=CustomerSubscriptionOut)
async def pause_or_resume_subscription(
    sub_id: uuid.UUID,
    request: Request,
    customer: User = Depends(require_roles(UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
):
    """OQ-003: Pausing requires >=1 undispatched upcoming meal; resuming enforces max pause duration & extends elapsed meals."""
    sub = (
        await db.execute(
            select(CustomerSubscription)
            .where(CustomerSubscription.id == sub_id, CustomerSubscription.customer_id == customer.id)
            .options(selectinload(CustomerSubscription.fulfilments))
            .with_for_update()
        )
    ).scalar_one_or_none()
    if not sub:
        raise HTTPException(status_code=404, detail="Subscription not found")
    if sub.status not in (SubscriptionStatus.ACTIVE, SubscriptionStatus.PAUSED):
        raise HTTPException(
            status_code=409,
            detail=f"Cannot pause/resume subscription in state '{sub.status.value}'",
        )

    now = datetime.now(UTC)
    today_ist = ist_today()
    kitchen = (await db.execute(select(Kitchen).where(Kitchen.id == sub.kitchen_id))).scalar_one()

    if sub.status == SubscriptionStatus.ACTIVE:
        pausable = [
            f
            for f in sub.fulfilments
            if f.status == FulfilmentStatus.SCHEDULED and f.scheduled_date >= today_ist and f.order_id is None
        ]
        if not pausable:
            raise HTTPException(
                status_code=409,
                detail="No upcoming undispatched meals available to pause",
            )
        sub.status = SubscriptionStatus.PAUSED
        sub.paused_at = now
        action_word = "paused"
        for f in pausable:
            f.status = FulfilmentStatus.PAUSED
    else:
        cfg = await get_or_create_platform_config(db)
        if sub.paused_at is not None and now > sub.paused_at + timedelta(days=cfg.max_subscription_pause_days):
            refund_ids, exp_notifs = await cancel_subscription_and_queue_refunds(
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
            await db.commit()
            for rid in refund_ids:
                await request.app.state.arq.enqueue_job("process_refund", rid)
            await enqueue_push_deliveries(request.app.state.arq, exp_notifs)
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Subscription remained paused past the {cfg.max_subscription_pause_days}-day limit "
                    "and has been cancelled with refund"
                ),
            )

        if not kitchen.is_active or not is_fssai_valid(kitchen.fssai_valid_until):
            raise HTTPException(
                status_code=409,
                detail="Cannot resume subscription while kitchen is inactive or FSSAI-expired",
            )
        plan = (await db.execute(select(SubscriptionPlan).where(SubscriptionPlan.id == sub.plan_id))).scalar_one()
        eligible_set = set(plan.eligible_days or WEEKDAY_NAMES)

        sub.status = SubscriptionStatus.ACTIVE
        sub.paused_at = None
        action_word = "resumed"

        past_paused = [f for f in sub.fulfilments if f.status == FulfilmentStatus.PAUSED and f.scheduled_date < today_ist]
        future_paused = [f for f in sub.fulfilments if f.status == FulfilmentStatus.PAUSED and f.scheduled_date >= today_ist]
        for f in future_paused:
            f.status = FulfilmentStatus.SCHEDULED

        if past_paused:
            occupied_pairs = {
                (f.scheduled_date, f.meal_slot)
                for f in sub.fulfilments
                if f.status == FulfilmentStatus.SCHEDULED and f.scheduled_date >= today_ist
            }
            max_existing_date = max((f.scheduled_date for f in sub.fulfilments), default=today_ist)
            cursor = max(today_ist, max_existing_date)

            by_old_date: dict[date, list[SubscriptionFulfilment]] = {}
            for f in sorted(past_paused, key=lambda x: (x.scheduled_date, x.meal_slot)):
                by_old_date.setdefault(f.scheduled_date, []).append(f)

            for _old_date, day_group in by_old_date.items():
                while True:
                    if WEEKDAY_NAMES[cursor.weekday()] in eligible_set and all(
                        (cursor, item.meal_slot) not in occupied_pairs for item in day_group
                    ):
                        for item in day_group:
                            item.scheduled_date = cursor
                            item.status = FulfilmentStatus.SCHEDULED
                            occupied_pairs.add((cursor, item.meal_slot))
                        cursor += timedelta(days=1)
                        break
                    cursor += timedelta(days=1)

    notifs = [
        await create_notification(
            db,
            user_id=sub.customer_id,
            category=NotificationCategory.SUBSCRIPTION,
            title=f"Subscription {action_word}: {sub.plan_title_snapshot}",
            body=f"Your meal plan has been {action_word}.",
            entity_type="subscription",
            entity_id=str(sub.id),
            is_transactional=True,
        ),
        await create_notification(
            db,
            user_id=kitchen.owner_id,
            category=NotificationCategory.SUBSCRIPTION,
            title=f"Subscriber {action_word} plan",
            body=f"Customer {action_word} subscription '{sub.plan_title_snapshot}'.",
            entity_type="subscription",
            entity_id=str(sub.id),
            is_transactional=True,
        ),
    ]
    await db.commit()
    await enqueue_push_deliveries(request.app.state.arq, notifs)
    return _serialize_sub(await _load_sub(db, sub.id, customer.id))


@router.post("/{sub_id}/skip-next", response_model=CustomerSubscriptionOut)
async def skip_next_meal(
    sub_id: uuid.UUID,
    request: Request,
    customer: User = Depends(require_roles(UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
):
    """OQ-003: Skipping an upcoming meal immediately refunds prepaid value (kitchen is credited only on delivery)."""
    sub = (
        await db.execute(
            select(CustomerSubscription)
            .where(CustomerSubscription.id == sub_id, CustomerSubscription.customer_id == customer.id)
            .options(selectinload(CustomerSubscription.fulfilments))
            .with_for_update()
        )
    ).scalar_one_or_none()
    if not sub:
        raise HTTPException(status_code=404, detail="Subscription not found")
    if sub.status != SubscriptionStatus.ACTIVE:
        raise HTTPException(status_code=409, detail="Only active subscriptions can skip an upcoming meal")

    today_ist = ist_today()
    next_meal = next(
        (
            f for f in sub.fulfilments
            if f.status == FulfilmentStatus.SCHEDULED and f.scheduled_date >= today_ist and f.order_id is None
        ),
        None,
    )
    if not next_meal:
        raise HTTPException(status_code=409, detail="No upcoming scheduled meals to skip")

    next_meal.status = FulfilmentStatus.SKIPPED
    maybe_complete_subscription(sub)
    refund_id: str | None = None

    if sub.payment_option == SubscriptionPaymentOption.PER_MEAL:
        pending_pays = (
            await db.execute(
                select(Payment).where(
                    Payment.fulfilment_id == next_meal.id,
                    Payment.status == PaymentStatus.PENDING,
                )
            )
        ).scalars().all()
        for p in pending_pays:
            p.status = PaymentStatus.EXPIRED
        next_meal.payment_deadline_at = None

        if next_meal.payment_status == PaymentStatus.PAID:
            paid_payment = (
                await db.execute(
                    select(Payment).where(
                        Payment.fulfilment_id == next_meal.id,
                        Payment.status == PaymentStatus.PAID,
                    )
                )
            ).scalars().first()
            if paid_payment:
                pay_rem = await remaining_refundable_amount(db, paid_payment)
                target_rem = await remaining_target_refundable_amount(
                    db, max_amount=sub.per_meal_price_snapshot, fulfilment_id=next_meal.id
                )
                amt = min(sub.per_meal_price_snapshot, pay_rem, target_rem)
                if amt > Decimal("0.00"):
                    refund = Refund(
                        fulfilment_id=next_meal.id,
                        payment_id=paid_payment.id,
                        amount=amt,
                        reason=f"Refund for skipped prepaid meal ({next_meal.scheduled_date.isoformat()} {next_meal.meal_slot})",
                    )
                    db.add(refund)
                    await db.flush()
                    refund_id = str(refund.id)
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
                db, max_amount=raw_amt, fulfilment_id=next_meal.id
            )
            amt = min(raw_amt, pay_rem, target_rem)
            if amt > Decimal("0.00"):
                refund = Refund(
                    fulfilment_id=next_meal.id,
                    payment_id=paid_sub_pay.id,
                    amount=amt,
                    reason=f"Pro-rata refund for skipped full-plan meal ({next_meal.scheduled_date.isoformat()} {next_meal.meal_slot})",
                )
                db.add(refund)
                await db.flush()
                refund_id = str(refund.id)

    kitchen = (await db.execute(select(Kitchen).where(Kitchen.id == sub.kitchen_id))).scalar_one()
    notifs = [
        await create_notification(
            db,
            user_id=sub.customer_id,
            category=NotificationCategory.SUBSCRIPTION,
            title=f"Meal skipped ({next_meal.scheduled_date.isoformat()} {next_meal.meal_slot})",
            body=f"Skipped upcoming meal on {sub.plan_title_snapshot}."
            + (" Refund initiated." if refund_id else ""),
            entity_type="subscription",
            entity_id=str(sub.id),
            is_transactional=True,
        ),
        await create_notification(
            db,
            user_id=kitchen.owner_id,
            category=NotificationCategory.SUBSCRIPTION,
            title=f"Subscriber skipped {next_meal.meal_slot} ({next_meal.scheduled_date.isoformat()})",
            body=f"Customer skipped {next_meal.meal_slot} on '{sub.plan_title_snapshot}'.",
            entity_type="subscription",
            entity_id=str(sub.id),
            is_transactional=True,
        ),
    ]
    await db.commit()
    if refund_id:
        await request.app.state.arq.enqueue_job("process_refund", refund_id)
    await enqueue_push_deliveries(request.app.state.arq, notifs)

    return _serialize_sub(await _load_sub(db, sub.id, customer.id), refund_initiated=refund_id is not None)


@router.post("/{sub_id}/cancel", response_model=CustomerSubscriptionOut)
async def cancel_subscription(
    sub_id: uuid.UUID,
    request: Request,
    customer: User = Depends(require_roles(UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
):
    sub = (
        await db.execute(
            select(CustomerSubscription)
            .where(CustomerSubscription.id == sub_id, CustomerSubscription.customer_id == customer.id)
            .options(selectinload(CustomerSubscription.fulfilments))
            .with_for_update()
        )
    ).scalar_one_or_none()
    if not sub:
        raise HTTPException(status_code=404, detail="Subscription not found")
    if sub.status in (SubscriptionStatus.CANCELLED, SubscriptionStatus.EXPIRED, SubscriptionStatus.COMPLETED):
        raise HTTPException(status_code=409, detail=f"Subscription is already '{sub.status.value}'")

    refund_ids, notifs = await cancel_subscription_and_queue_refunds(
        db,
        sub=sub,
        reason_prefix="Pro-rata subscription cancellation refund",
        customer_notif_title=f"Subscription cancelled: {sub.plan_title_snapshot}",
        customer_notif_body="Your subscription has been cancelled.",
        kitchen_notif_title="Subscription cancelled by customer",
        kitchen_notif_body=f"Customer cancelled '{sub.plan_title_snapshot}'.",
    )
    await db.commit()
    for rid in refund_ids:
        await request.app.state.arq.enqueue_job("process_refund", rid)
    await enqueue_push_deliveries(request.app.state.arq, notifs)

    return _serialize_sub(await _load_sub(db, sub.id, customer.id), refund_initiated=bool(refund_ids))


@router.patch("/plans/{plan_id}", response_model=SubscriptionPlanOut)
async def update_subscription_plan(
    plan_id: uuid.UUID,
    body: SubscriptionPlanUpdate,
    owner: User = Depends(require_roles(UserRole.KITCHEN)),
    db: AsyncSession = Depends(get_db),
):
    kitchen = (await db.execute(select(Kitchen).where(Kitchen.owner_id == owner.id))).scalar_one_or_none()
    if not kitchen:
        raise HTTPException(status_code=404, detail="Kitchen profile not found")

    plan = (
        await db.execute(
            select(SubscriptionPlan).where(
                SubscriptionPlan.id == plan_id,
                SubscriptionPlan.kitchen_id == kitchen.id,
            )
        )
    ).scalar_one_or_none()
    if not plan:
        raise HTTPException(status_code=404, detail="Subscription plan not found")

    updates = body.model_dump(exclude_unset=True)
    if "slots" in updates:
        invalid_slots = [s for s in updates["slots"] if s not in set(kitchen.meal_slots or [])]
        if invalid_slots:
            raise HTTPException(
                status_code=422,
                detail=f"Plan slots {invalid_slots} are not supported by kitchen meal_slots {kitchen.meal_slots}",
            )
    if "eligible_days" in updates:
        invalid_days = [d for d in updates["eligible_days"] if d not in set(kitchen.operating_days or [])]
        if invalid_days:
            raise HTTPException(
                status_code=422,
                detail=f"Plan eligible_days {invalid_days} are outside kitchen operating_days {kitchen.operating_days}",
            )

    for field, value in updates.items():
        setattr(plan, field, value)
    if "slots" in updates:
        plan.total_meals = plan.duration_days * len(plan.slots)
    await db.commit()
    await db.refresh(plan)
    return plan


@router.delete("/plans/{plan_id}", status_code=status.HTTP_204_NO_CONTENT)
async def deactivate_subscription_plan(
    plan_id: uuid.UUID,
    owner: User = Depends(require_roles(UserRole.KITCHEN)),
    db: AsyncSession = Depends(get_db),
):
    kitchen = (await db.execute(select(Kitchen).where(Kitchen.owner_id == owner.id))).scalar_one_or_none()
    if not kitchen:
        raise HTTPException(status_code=404, detail="Kitchen profile not found")

    plan = (
        await db.execute(
            select(SubscriptionPlan).where(
                SubscriptionPlan.id == plan_id,
                SubscriptionPlan.kitchen_id == kitchen.id,
            )
        )
    ).scalar_one_or_none()
    if not plan:
        raise HTTPException(status_code=404, detail="Subscription plan not found")

    plan.is_active = False
    await db.commit()