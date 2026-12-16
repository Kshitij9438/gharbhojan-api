from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import secrets
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.database import get_db
from app.core.security import require_roles
from app.domain.geo import haversine_km, is_fssai_valid, ist_today
from app.domain.notifications import create_notification, enqueue_push_deliveries
from app.domain.order_machine import DomainRuleError
from app.models import (
    CustomerAddress,
    CustomerSubscription,
    FulfilmentStatus,
    Kitchen,
    KitchenApplicationStatus,
    KitchenLedgerEntry,
    LedgerEntryType,
    Locality,
    NotificationCategory,
    Order,
    OrderStatus,
    Payment,
    PaymentMethod,
    PaymentStatus,
    PayoutStatus,
    PlatformConfig,
    Refund,
    SubscriptionFulfilment,
    SubscriptionPaymentOption,
    SubscriptionPlan,
    SubscriptionPlanType,
    SubscriptionStatus,
    User,
    UserRole,
)
from app.schemas.slice2 import RefundOut
from app.schemas.slice4 import (
    CustomerSubscriptionOut,
    FulfilmentOut,
    FulfilmentPaymentRequest,
    FulfilmentPaymentResponse,
    SubscribeRequest,
    SubscriptionPlanCreate,
    SubscriptionPlanOut,
)

router = APIRouter(prefix="/subscriptions", tags=["subscriptions"])

WEEKDAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


async def _get_config(db: AsyncSession) -> PlatformConfig:
    cfg = (await db.execute(select(PlatformConfig).where(PlatformConfig.key == "default"))).scalar_one_or_none()
    if cfg:
        return cfg
    cfg = PlatformConfig(key="default")
    db.add(cfg)
    await db.flush()
    return cfg


def _serialize_sub(
    sub: CustomerSubscription,
    *,
    payment_reference: str | None = None,
    refund_initiated: bool = False,
) -> CustomerSubscriptionOut:
    remaining = sum(
        1 for f in sub.fulfilments if f.status in (FulfilmentStatus.SCHEDULED, FulfilmentStatus.PAUSED)
    )
    served = sum(1 for f in sub.fulfilments if f.status == FulfilmentStatus.DELIVERED)
    skipped = sum(1 for f in sub.fulfilments if f.status == FulfilmentStatus.SKIPPED)
    return CustomerSubscriptionOut(
        id=sub.id,
        kitchen_id=sub.kitchen_id,
        plan_id=sub.plan_id,
        plan_title_snapshot=sub.plan_title_snapshot,
        plan_type=sub.plan_type,
        payment_option=sub.payment_option,
        price_snapshot=sub.price_snapshot,
        per_meal_price_snapshot=sub.per_meal_price_snapshot,
        start_date=sub.start_date,
        status=sub.status,
        payment_deadline_at=sub.payment_deadline_at,
        remaining_meals=remaining,
        served_meals=served,
        skipped_meals=skipped,
        payment_reference=payment_reference,
        refund_initiated=refund_initiated,
        fulfilments=[FulfilmentOut.model_validate(f) for f in sub.fulfilments],
    )


async def _load_sub(db: AsyncSession, sub_id: uuid.UUID, customer_id: uuid.UUID) -> CustomerSubscription:
    sub = (
        await db.execute(
            select(CustomerSubscription)
            .where(CustomerSubscription.id == sub_id, CustomerSubscription.customer_id == customer_id)
            .options(selectinload(CustomerSubscription.fulfilments))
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


@router.post("", response_model=CustomerSubscriptionOut, status_code=status.HTTP_201_CREATED)
async def subscribe_to_plan(
    body: SubscribeRequest,
    request: Request,
    customer: User = Depends(require_roles(UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
):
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

    now = datetime.now(timezone.utc)
    active_subs = (
        await db.execute(
            select(func.count(CustomerSubscription.id)).where(
                CustomerSubscription.plan_id == plan.id,
                CustomerSubscription.status.in_([SubscriptionStatus.ACTIVE, SubscriptionStatus.PENDING_PAYMENT]),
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

    cfg = await _get_config(db)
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
        address_snapshot={
            "label": addr.label,
            "line1": addr.line1,
            "area": addr.area,
            "city": addr.city,
            "pincode": addr.pincode,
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
    if is_full_plan:
        payment_ref = f"UPI_SUB_{secrets.token_hex(6).upper()}"
        db.add(
            Payment(
                subscription_id=sub.id,
                method=PaymentMethod.UPI,
                amount=plan.price,
                status=PaymentStatus.PENDING,
                provider_reference=payment_ref,
            )
        )

    await db.commit()

    if is_full_plan:
        await request.app.state.arq.enqueue_job(
            "expire_unpaid_subscription",
            str(sub.id),
            _defer_by=timedelta(seconds=cfg.upi_payment_seconds),
        )

    loaded = await _load_sub(db, sub.id, customer.id)
    return _serialize_sub(loaded, payment_reference=payment_ref)


@router.post("/{sub_id}/payment/retry", response_model=CustomerSubscriptionOut)
async def retry_subscription_payment(
    sub_id: uuid.UUID,
    customer: User = Depends(require_roles(UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
):
    """Item 3: Re-initiate UPI payment for an unexpired pending_payment subscription."""
    now = datetime.now(timezone.utc)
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

    new_ref = f"UPI_SUB_{secrets.token_hex(6).upper()}"
    db.add(
        Payment(
            subscription_id=sub.id,
            method=PaymentMethod.UPI,
            amount=sub.price_snapshot,
            status=PaymentStatus.PENDING,
            provider_reference=new_ref,
        )
    )
    await db.commit()
    return _serialize_sub(await _load_sub(db, sub.id, customer.id), payment_reference=new_ref)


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
    customer: User = Depends(require_roles(UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
):
    """FR-053 (Item 1): Select UPI or COD payment for an individual per-meal subscription fulfilment."""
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
    if fulfilment.payment_status in (PaymentStatus.PAID, PaymentStatus.COD_SELECTED):
        raise HTTPException(status_code=409, detail="Payment already confirmed for this meal")

    now = datetime.now(timezone.utc)
    cfg = await _get_config(db)
    provider_ref: str | None = None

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
        db.add(
            Payment(
                fulfilment_id=fulfilment.id,
                method=PaymentMethod.COD,
                amount=sub.per_meal_price_snapshot,
                status=PaymentStatus.COD_SELECTED,
            )
        )
    else:
        provider_ref = f"UPI_MEAL_{secrets.token_hex(6).upper()}"
        fulfilment.payment_method = PaymentMethod.UPI
        fulfilment.payment_status = PaymentStatus.PENDING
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
    await db.refresh(fulfilment)
    return FulfilmentPaymentResponse(
        fulfilment=FulfilmentOut.model_validate(fulfilment),
        provider_reference=provider_ref,
    )


@router.post("/fulfilments/{fulfilment_id}/deliver", response_model=FulfilmentOut)
async def mark_fulfilment_delivered(
    fulfilment_id: uuid.UUID,
    request: Request,
    owner: User = Depends(require_roles(UserRole.KITCHEN)),
    db: AsyncSession = Depends(get_db),
):
    """FR-053 & FR-055: Deliver a subscription meal only after payment gate is satisfied; credit per-meal ledger."""
    kitchen = (await db.execute(select(Kitchen).where(Kitchen.owner_id == owner.id))).scalar_one_or_none()
    if not kitchen:
        raise HTTPException(status_code=404, detail="Kitchen not found")

    fulfilment = (
        await db.execute(
            select(SubscriptionFulfilment)
            .where(
                SubscriptionFulfilment.id == fulfilment_id,
                SubscriptionFulfilment.kitchen_id == kitchen.id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if not fulfilment:
        raise HTTPException(status_code=404, detail="Subscription fulfilment not found")
    if fulfilment.status != FulfilmentStatus.SCHEDULED:
        raise HTTPException(status_code=409, detail=f"Cannot deliver fulfilment in state '{fulfilment.status.value}'")

    sub = (
        await db.execute(
            select(CustomerSubscription)
            .where(CustomerSubscription.id == fulfilment.subscription_id)
            .with_for_update()
        )
    ).scalar_one()
    if sub.status != SubscriptionStatus.ACTIVE:
        raise HTTPException(status_code=409, detail=f"Subscription is not active ('{sub.status.value}')")

    if sub.payment_option == SubscriptionPaymentOption.PER_MEAL:
        if fulfilment.payment_status not in (PaymentStatus.PAID, PaymentStatus.COD_SELECTED):
            raise HTTPException(
                status_code=409,
                detail="Per-meal fulfilment cannot be delivered until UPI is verified or COD is selected",
            )
        if fulfilment.payment_method == PaymentMethod.COD:
            fulfilment.payment_status = PaymentStatus.PAID
            cod_pay = (
                await db.execute(
                    select(Payment).where(
                        Payment.fulfilment_id == fulfilment.id,
                        Payment.method == PaymentMethod.COD,
                    )
                )
            ).scalars().first()
            if cod_pay:
                cod_pay.status = PaymentStatus.PAID
                cod_pay.verified_at = datetime.now(timezone.utc)

        cfg = await _get_config(db)
        commission = (sub.per_meal_price_snapshot * cfg.commission_rate).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        net = (sub.per_meal_price_snapshot - commission).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        db.add(
            KitchenLedgerEntry(
                kitchen_id=sub.kitchen_id,
                subscription_id=sub.id,
                entry_type=LedgerEntryType.CUSTOMER_MEAL_SUBSCRIPTION,
                description=f"Per-meal subscription delivery — {sub.plan_title_snapshot} ({fulfilment.scheduled_date} {fulfilment.meal_slot})",
                gross_amount=sub.per_meal_price_snapshot,
                commission_amount=commission,
                adjustment_amount=Decimal("0.00"),
                net_amount=net,
                payout_status=PayoutStatus.PENDING,
            )
        )

    fulfilment.status = FulfilmentStatus.DELIVERED
    notif = await create_notification(
        db,
        user_id=sub.customer_id,
        category=NotificationCategory.SUBSCRIPTION,
        title=f"Subscription meal delivered ({fulfilment.meal_slot})",
        body=f"{sub.plan_title_snapshot} meal for {fulfilment.scheduled_date.isoformat()} has been delivered.",
        entity_type="subscription_fulfilment",
        entity_id=str(fulfilment.id),
        is_transactional=True,
    )
    await db.commit()
    await enqueue_push_deliveries(request.app.state.arq, [notif])
    await db.refresh(fulfilment)
    return fulfilment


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
    customer: User = Depends(require_roles(UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
):
    sub = await _load_sub(db, sub_id, customer.id)
    if sub.status not in (SubscriptionStatus.ACTIVE, SubscriptionStatus.PAUSED):
        raise HTTPException(
            status_code=409,
            detail=f"Cannot pause/resume subscription in state '{sub.status.value}'",
        )

    if sub.status == SubscriptionStatus.ACTIVE:
        sub.status = SubscriptionStatus.PAUSED
        for f in sub.fulfilments:
            if f.status == FulfilmentStatus.SCHEDULED:
                f.status = FulfilmentStatus.PAUSED
    else:
        sub.status = SubscriptionStatus.ACTIVE
        for f in sub.fulfilments:
            if f.status == FulfilmentStatus.PAUSED:
                f.status = FulfilmentStatus.SCHEDULED

    await db.commit()
    return _serialize_sub(await _load_sub(db, sub.id, customer.id))


@router.post("/{sub_id}/skip-next", response_model=CustomerSubscriptionOut)
async def skip_next_meal(
    sub_id: uuid.UUID,
    request: Request,
    customer: User = Depends(require_roles(UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
):
    sub = await _load_sub(db, sub_id, customer.id)
    if sub.status != SubscriptionStatus.ACTIVE:
        raise HTTPException(status_code=409, detail="Only active subscriptions can skip an upcoming meal")

    today_ist = ist_today()
    next_meal = next(
        (f for f in sub.fulfilments if f.status == FulfilmentStatus.SCHEDULED and f.scheduled_date >= today_ist),
        None,
    )
    if not next_meal:
        raise HTTPException(status_code=409, detail="No upcoming scheduled meals to skip")

    next_meal.status = FulfilmentStatus.SKIPPED
    refund_id: str | None = None

    if sub.payment_option == SubscriptionPaymentOption.PER_MEAL and next_meal.payment_status == PaymentStatus.PAID:
        paid_payment = (
            await db.execute(
                select(Payment).where(
                    Payment.fulfilment_id == next_meal.id,
                    Payment.status == PaymentStatus.PAID,
                )
            )
        ).scalars().first()
        refund = Refund(
            fulfilment_id=next_meal.id,
            payment_id=paid_payment.id if paid_payment else None,
            amount=sub.per_meal_price_snapshot,
            reason=f"Refund for skipped prepaid meal ({next_meal.scheduled_date.isoformat()} {next_meal.meal_slot})",
        )
        db.add(refund)
        await db.flush()
        refund_id = str(refund.id)

    await db.commit()
    if refund_id:
        await request.app.state.arq.enqueue_job("process_refund", refund_id)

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
    if sub.status in (SubscriptionStatus.CANCELLED, SubscriptionStatus.EXPIRED):
        raise HTTPException(status_code=409, detail="Subscription already cancelled or expired")

    total_meals = len(sub.fulfilments)
    unserved_fulfilments = [
        f for f in sub.fulfilments if f.status in (FulfilmentStatus.SCHEDULED, FulfilmentStatus.PAUSED)
    ]
    unserved_meals = len(unserved_fulfilments)

    sub.status = SubscriptionStatus.CANCELLED
    for f in unserved_fulfilments:
        f.status = FulfilmentStatus.CANCELLED

    pending_payments = (
        await db.execute(
            select(Payment).where(
                Payment.subscription_id == sub.id,
                Payment.status == PaymentStatus.PENDING,
            )
        )
    ).scalars().all()
    for p in pending_payments:
        p.status = PaymentStatus.EXPIRED

    refund_ids: list[str] = []

    if sub.payment_option == SubscriptionPaymentOption.FULL_PLAN:
        paid_payment = (
            await db.execute(
                select(Payment).where(
                    Payment.subscription_id == sub.id,
                    Payment.status == PaymentStatus.PAID,
                )
            )
        ).scalars().first()

        if paid_payment and total_meals > 0 and unserved_meals > 0:
            ratio = Decimal(unserved_meals) / Decimal(total_meals)
            refund_amount = (sub.price_snapshot * ratio).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

            refund = Refund(
                subscription_id=sub.id,
                payment_id=paid_payment.id,
                amount=refund_amount,
                reason=f"Pro-rata subscription cancellation refund ({unserved_meals}/{total_meals} unserved meals)",
            )
            db.add(refund)
            await db.flush()
            refund_ids.append(str(refund.id))

            orig_ledger = (
                await db.execute(
                    select(KitchenLedgerEntry).where(
                        KitchenLedgerEntry.subscription_id == sub.id,
                        KitchenLedgerEntry.entry_type == LedgerEntryType.CUSTOMER_MEAL_SUBSCRIPTION,
                    )
                )
            ).scalars().first()
            if orig_ledger:
                rev_comm = -(orig_ledger.commission_amount * ratio).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                rev_net = -(orig_ledger.net_amount * ratio).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                db.add(
                    KitchenLedgerEntry(
                        kitchen_id=sub.kitchen_id,
                        subscription_id=sub.id,
                        entry_type=LedgerEntryType.ADJUSTMENT,
                        description=f"Reversal for cancelled subscription — {sub.plan_title_snapshot} ({unserved_meals}/{total_meals} unserved)",
                        gross_amount=Decimal("0.00"),
                        commission_amount=rev_comm,
                        adjustment_amount=rev_net,
                        net_amount=rev_net,
                        payout_status=PayoutStatus.PENDING,
                    )
                )
    else:
        # Per-meal plan: expire pending fulfilment intents & refund any already prepaid unserved meals
        for f in unserved_fulfilments:
            f_payments = (
                await db.execute(select(Payment).where(Payment.fulfilment_id == f.id))
            ).scalars().all()
            for p in f_payments:
                if p.status == PaymentStatus.PENDING:
                    p.status = PaymentStatus.EXPIRED
                elif p.status == PaymentStatus.PAID and p.method == PaymentMethod.UPI:
                    refund = Refund(
                        fulfilment_id=f.id,
                        payment_id=p.id,
                        amount=p.amount,
                        reason=f"Cancelled prepaid subscription meal ({f.scheduled_date.isoformat()} {f.meal_slot})",
                    )
                    db.add(refund)
                    await db.flush()
                    refund_ids.append(str(refund.id))

    await db.commit()
    for rid in refund_ids:
        await request.app.state.arq.enqueue_job("process_refund", rid)

    return _serialize_sub(await _load_sub(db, sub.id, customer.id), refund_initiated=bool(refund_ids))