import uuid
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.database import get_db
from app.domain.config import get_or_create_platform_config
from app.domain.dispatch import get_penalized_kitchen_ids
from app.domain.geo import haversine_km, is_fssai_valid, ist_today
from app.models import (
    CustomerSubscription,
    FulfilmentStatus,
    Kitchen,
    KitchenApplicationStatus,
    Locality,
    MenuItem,
    Order,
    OrderStatus,
    SubscriptionFulfilment,
    SubscriptionStatus,
)
from app.schemas.slice1 import KitchenPublicOut, MenuItemOut

router = APIRouter(prefix="/customer", tags=["customer"])


@router.get("/kitchens", response_model=list[KitchenPublicOut])
async def discover_kitchens(
    lat: float = Query(..., ge=-90, le=90),
    lng: float = Query(..., ge=-180, le=180),
    cuisine: str | None = None,
    open_only: bool = False,
    veg_only: bool = False,
    max_price: Decimal | None = Query(default=None, gt=0),
    min_rating: Decimal | None = None,
    service_date: date | None = None,
    q: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    stmt = (
        select(Kitchen, Locality)
        .join(Locality, Kitchen.locality_id == Locality.id)
        .options(selectinload(Kitchen.menu_items))
        .where(
            Kitchen.application_status == KitchenApplicationStatus.APPROVED,
            Kitchen.is_active.is_(True),
            Locality.is_active.is_(True),
        )
    )
    if open_only:
        stmt = stmt.where(Kitchen.is_open.is_(True))
    if min_rating is not None:
        stmt = stmt.where(Kitchen.rating_avg >= min_rating)

    rows = (await db.execute(stmt)).all()

    # NFR-018: Exclude kitchens with missing or expired FSSAI licences
    valid_rows = [(k, loc) for k, loc in rows if is_fssai_valid(k.fssai_valid_until)]
    if not valid_rows:
        return []

    kitchens_list = [k for k, _ in valid_rows]
    kitchen_ids = [k.id for k in kitchens_list]

    # FR-017: Exclude kitchens that have already hit daily_capacity (orders + undispatched subscription meals)
    target_date = service_date or ist_today()
    order_counts_rows = (
        await db.execute(
            select(Order.kitchen_id, func.count(Order.id))
            .where(
                Order.kitchen_id.in_(kitchen_ids),
                Order.service_date == target_date,
                Order.status.notin_([OrderStatus.REJECTED, OrderStatus.CANCELLED]),
            )
            .group_by(Order.kitchen_id)
        )
    ).all()
    order_counts = {kid: int(cnt) for kid, cnt in order_counts_rows}

    sub_counts_rows = (
        await db.execute(
            select(SubscriptionFulfilment.kitchen_id, func.count(SubscriptionFulfilment.id))
            .join(CustomerSubscription, SubscriptionFulfilment.subscription_id == CustomerSubscription.id)
            .where(
                SubscriptionFulfilment.kitchen_id.in_(kitchen_ids),
                SubscriptionFulfilment.scheduled_date == target_date,
                SubscriptionFulfilment.order_id.is_(None),
                SubscriptionFulfilment.status.in_([FulfilmentStatus.SCHEDULED, FulfilmentStatus.PAUSED]),
                CustomerSubscription.status.in_([SubscriptionStatus.ACTIVE, SubscriptionStatus.PAUSED]),
            )
            .group_by(SubscriptionFulfilment.kitchen_id)
        )
    ).all()
    sub_counts = {kid: int(cnt) for kid, cnt in sub_counts_rows}

    # Bug 1: Always flush default PlatformConfig row before reading defaults
    cfg = await get_or_create_platform_config(db)
    penalized_ids = await get_penalized_kitchen_ids(db, kitchens_list, cfg)

    ranked: list[tuple[bool, Decimal, KitchenPublicOut]] = []
    for kitchen, locality in valid_rows:
        total_load = order_counts.get(kitchen.id, 0) + sub_counts.get(kitchen.id, 0)
        if total_load >= kitchen.daily_capacity:
            continue

        dist = haversine_km(lat, lng, float(kitchen.latitude), float(kitchen.longitude))
        if dist > float(locality.service_radius_km):
            continue
        if cuisine and cuisine not in kitchen.cuisines:
            continue

        active_items = [m for m in kitchen.menu_items if m.is_active]
        if veg_only and not any(m.is_veg and m.is_available for m in active_items):
            continue
        if max_price is not None and not any(m.price <= max_price and m.is_available for m in active_items):
            continue

        if q:
            needle = q.lower()
            kitchen_text = f"{kitchen.name} {kitchen.specialty} {' '.join(kitchen.cuisines)}".lower()
            item_text = " ".join(f"{m.name} {m.description}" for m in active_items).lower()
            if needle not in kitchen_text and needle not in item_text:
                continue

        available_preps = [m.prep_time_mins for m in active_items if m.is_available]
        est_prep = min(available_preps) if available_preps else None

        dist_dec = Decimal(str(dist)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        fee = (locality.base_delivery_fee + (dist_dec * locality.per_km_delivery_fee)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        out = KitchenPublicOut.model_validate(kitchen)
        out.distance_km = dist_dec
        out.estimated_delivery_fee = fee
        out.estimated_prep_mins = est_prep
        ranked.append((kitchen.id in penalized_ids, dist_dec, out))

    ranked.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in ranked]


@router.get("/kitchens/{kitchen_id}/menu", response_model=list[MenuItemOut])
async def get_kitchen_menu(
    kitchen_id: uuid.UUID,
    order_type: str | None = Query(default=None, pattern="^(immediate|scheduled|preorder)$"),
    db: AsyncSession = Depends(get_db),
):
    kitchen = (
        await db.execute(
            select(Kitchen).where(
                Kitchen.id == kitchen_id,
                Kitchen.application_status == KitchenApplicationStatus.APPROVED,
                Kitchen.is_active.is_(True),
            )
        )
    ).scalar_one_or_none()
    if not kitchen or not is_fssai_valid(kitchen.fssai_valid_until):
        raise HTTPException(status_code=404, detail="Kitchen not found or not available")

    items = (
        await db.execute(
            select(MenuItem).where(MenuItem.kitchen_id == kitchen.id, MenuItem.is_active.is_(True))
        )
    ).scalars().all()

    if order_type:
        items = [i for i in items if order_type in i.allowed_order_types]
    return list(items)