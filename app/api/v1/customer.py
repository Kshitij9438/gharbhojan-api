from decimal import Decimal, ROUND_HALF_UP
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.database import get_db
from app.domain.geo import haversine_km
from app.models import (
    Kitchen,
    KitchenApplicationStatus,
    KitchenIncident,
    KitchenPenaltyAction,
    Locality,
    MenuItem,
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

    # FR-097: Identify kitchens currently under REDUCED_VISIBILITY penalty
    penalized_ids = set(
        (
            await db.execute(
                select(KitchenIncident.kitchen_id).where(
                    KitchenIncident.action_taken == KitchenPenaltyAction.REDUCED_VISIBILITY
                )
            )
        ).scalars().all()
    )

    results: list[KitchenPublicOut] = []
    for kitchen, locality in rows:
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
        out.has_visibility_penalty = kitchen.id in penalized_ids
        results.append(out)

    # Penalized kitchens always sort after non-penalized kitchens
    results.sort(key=lambda k: (k.has_visibility_penalty, k.distance_km or Decimal("999")))
    return results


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
    if not kitchen:
        raise HTTPException(status_code=404, detail="Kitchen not found or not available")

    items = (
        await db.execute(
            select(MenuItem).where(MenuItem.kitchen_id == kitchen.id, MenuItem.is_active.is_(True))
        )
    ).scalars().all()

    if order_type:
        items = [i for i in items if order_type in i.allowed_order_types]
    return list(items)