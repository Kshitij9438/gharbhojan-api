from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.database import get_db
from app.core.security import require_roles
from app.models import (
    CustomerAddress,
    CustomerSubscription,
    FulfilmentStatus,
    Kitchen,
    KitchenApplicationStatus,
    KitchenLedgerEntry,
    LedgerEntryType,
    PayoutStatus,
    PlatformConfig,
    SubscriptionFulfilment,
    SubscriptionPaymentOption,
    SubscriptionPlan,
    SubscriptionStatus,
    User,
    UserRole,
)
from app.schemas.slice4 import (
    CustomerSubscriptionOut,
    FulfilmentOut,
    SubscribeRequest,
    SubscriptionPlanCreate,
    SubscriptionPlanOut,
)

router = APIRouter(prefix="/subscriptions", tags=["subscriptions"])


def _serialize_sub(sub: CustomerSubscription) -> CustomerSubscriptionOut:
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
        await db.execute(select(SubscriptionPlan).where(SubscriptionPlan.id == body.plan_id, SubscriptionPlan.is_active.is_(True)))
    ).scalar_one_or_none()
    if not plan:
        raise HTTPException(status_code=404, detail="Subscription plan not found")

    kitchen = (await db.execute(select(Kitchen).where(Kitchen.id == plan.kitchen_id))).scalar_one()
    if kitchen.application_status != KitchenApplicationStatus.APPROVED or not kitchen.is_active:
        raise HTTPException(status_code=400, detail="Kitchen is not currently accepting subscriptions")

    active_subs = (
        await db.execute(
            select(func.count(CustomerSubscription.id)).where(
                CustomerSubscription.plan_id == plan.id,
                CustomerSubscription.status == SubscriptionStatus.ACTIVE,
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
    if not addr:
        raise HTTPException(status_code=400, detail="Valid customer address required")

    start = body.start_date or (date.today() + timedelta(days=1))
    fulfilments: list[SubscriptionFulfilment] = []
    for day_offset in range(plan.duration_days):
        meal_date = start + timedelta(days=day_offset)
        for slot in plan.slots:
            fulfilments.append(
                SubscriptionFulfilment(
                    kitchen_id=plan.kitchen_id,
                    scheduled_date=meal_date,
                    meal_slot=slot,
                    status=FulfilmentStatus.SCHEDULED,
                )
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
        start_date=start,
        status=SubscriptionStatus.ACTIVE,
        fulfilments=fulfilments,
    )
    db.add(sub)
    await db.flush()

    # FR-089 & BR-021: Record customer meal-plan payout separately from kitchen platform fees
    if body.payment_option == SubscriptionPaymentOption.FULL_PLAN:
        cfg = (await db.execute(select(PlatformConfig).where(PlatformConfig.key == "default"))).scalar_one_or_none()
        rate = cfg.commission_rate if cfg else Decimal("0.1200")
        commission = (plan.price * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        net = (plan.price - commission).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        db.add(
            KitchenLedgerEntry(
                kitchen_id=plan.kitchen_id,
                subscription_id=sub.id,
                entry_type=LedgerEntryType.CUSTOMER_MEAL_SUBSCRIPTION,
                description=f"Customer meal plan subscription — {plan.title}",
                gross_amount=plan.price,
                commission_amount=commission,
                adjustment_amount=Decimal("0.00"),
                net_amount=net,
                payout_status=PayoutStatus.PENDING,
            )
        )

    await db.commit()
    loaded = await _load_sub(db, sub.id, customer.id)
    return _serialize_sub(loaded)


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


@router.post("/{sub_id}/pause-toggle", response_model=CustomerSubscriptionOut)
async def pause_or_resume_subscription(
    sub_id: uuid.UUID,
    customer: User = Depends(require_roles(UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
):
    sub = await _load_sub(db, sub_id, customer.id)
    if sub.status == SubscriptionStatus.CANCELLED:
        raise HTTPException(status_code=409, detail="Cancelled subscription cannot be modified")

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
    customer: User = Depends(require_roles(UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
):
    sub = await _load_sub(db, sub_id, customer.id)
    if sub.status == SubscriptionStatus.CANCELLED:
        raise HTTPException(status_code=409, detail="Subscription already cancelled")

    sub.status = SubscriptionStatus.CANCELLED
    for f in sub.fulfilments:
        if f.status in (FulfilmentStatus.SCHEDULED, FulfilmentStatus.PAUSED):
            f.status = FulfilmentStatus.CANCELLED

    await db.commit()
    return _serialize_sub(await _load_sub(db, sub.id, customer.id))