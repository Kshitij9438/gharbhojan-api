from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP
import secrets
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.database import get_db
from app.core.security import require_roles
from app.domain.geo import haversine_km, ist_today
from app.models import (
    CustomerAddress,
    CustomerSubscription,
    FulfilmentStatus,
    Kitchen,
    KitchenApplicationStatus,
    KitchenLedgerEntry,
    LedgerEntryType,
    Locality,
    Payment,
    PaymentMethod,
    PaymentStatus,
    PayoutStatus,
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
    SubscribeRequest,
    SubscriptionPlanCreate,
    SubscriptionPlanOut,
)

router = APIRouter(prefix="/subscriptions", tags=["subscriptions"])

WEEKDAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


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

    # duration_days represents the number of eligible serving days in the plan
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
        select(SubscriptionPlan)
        .join(Kitchen, SubscriptionPlan.kitchen_id == Kitchen.id)
        .where(
            SubscriptionPlan.is_active.is_(True),
            Kitchen.application_status == KitchenApplicationStatus.APPROVED,
            Kitchen.is_active.is_(True),
        )
    )
    if kitchen_id:
        stmt = stmt.where(SubscriptionPlan.kitchen_id == kitchen_id)
    rows = (await db.execute(stmt)).scalars().all()
    return list(rows)


@router.post("", response_model=CustomerSubscriptionOut, status_code=status.HTTP_201_CREATED)
async def subscribe_to_plan(
    body: SubscribeRequest,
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
                    )
                )
            serving_days_added += 1
        cursor += timedelta(days=1)

    initial_status = (
        SubscriptionStatus.PENDING_PAYMENT
        if body.payment_option == SubscriptionPaymentOption.FULL_PLAN
        else SubscriptionStatus.ACTIVE
    )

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
        fulfilments=fulfilments,
    )
    db.add(sub)
    await db.flush()

    payment_ref: str | None = None
    if body.payment_option == SubscriptionPaymentOption.FULL_PLAN:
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
    loaded = await _load_sub(db, sub.id, customer.id)
    return _serialize_sub(loaded, payment_reference=payment_ref)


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
    return [_serialize_sub(s) for s in rows]


@router.get("/{sub_id}/refunds", response_model=list[RefundOut])
async def list_subscription_refunds(
    sub_id: uuid.UUID,
    customer: User = Depends(require_roles(UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
):
    await _load_sub(db, sub_id, customer.id)
    rows = (
        await db.execute(
            select(Refund).where(Refund.subscription_id == sub_id).order_by(Refund.created_at.desc())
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
    customer: User = Depends(require_roles(UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
):
    sub = await _load_sub(db, sub_id, customer.id)
    if sub.status != SubscriptionStatus.ACTIVE:
        raise HTTPException(status_code=409, detail="Only active subscriptions can skip an upcoming meal")

    next_meal = next((f for f in sub.fulfilments if f.status == FulfilmentStatus.SCHEDULED), None)
    if not next_meal:
        raise HTTPException(status_code=409, detail="No remaining scheduled meals to skip")

    next_meal.status = FulfilmentStatus.SKIPPED
    await db.commit()
    return _serialize_sub(await _load_sub(db, sub.id, customer.id))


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
    unserved_meals = sum(
        1 for f in sub.fulfilments if f.status in (FulfilmentStatus.SCHEDULED, FulfilmentStatus.PAUSED)
    )

    sub.status = SubscriptionStatus.CANCELLED
    for f in sub.fulfilments:
        if f.status in (FulfilmentStatus.SCHEDULED, FulfilmentStatus.PAUSED):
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

    refund_id: str | None = None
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
        refund_id = str(refund.id)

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

    await db.commit()
    if refund_id:
        await request.app.state.arq.enqueue_job("process_refund", refund_id)

    return _serialize_sub(await _load_sub(db, sub.id, customer.id), refund_initiated=refund_id is not None)