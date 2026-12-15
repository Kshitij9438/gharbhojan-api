from decimal import Decimal, ROUND_HALF_UP
import math
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.models import Kitchen, KitchenApplicationStatus, Locality, MenuItem
from app.schemas.slice1 import KitchenPublicOut, MenuItemOut

router = APIRouter(prefix="/customer", tags=["customer"])


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


@router.get("/kitchens", response_model=list[KitchenPublicOut])
async def discover_kitchens(
    lat: float = Query(..., ge=-90, le=90),
    lng: float = Query(..., ge=-180, le=180),
    cuisine: str | None = None,
    open_only: bool = False,
    min_rating: Decimal | None = None,
    q: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    stmt = (
        select(Kitchen, Locality)
        .join(Locality, Kitchen.locality_id == Locality.id)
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
    results: list[KitchenPublicOut] = []

    for kitchen, locality in rows:
        dist = haversine_km(lat, lng, float(kitchen.latitude), float(kitchen.longitude))
        if dist > float(locality.service_radius_km):
            continue
        if cuisine and cuisine not in kitchen.cuisines:
            continue
        if q:
            needle = q.lower()
            haystack = f"{kitchen.name} {kitchen.specialty} {' '.join(kitchen.cuisines)}".lower()
            if needle not in haystack:
                continue

        dist_dec = Decimal(str(dist)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        fee = (locality.base_delivery_fee + (dist_dec * locality.per_km_delivery_fee)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        out = KitchenPublicOut.model_validate(kitchen)
        out.distance_km = dist_dec
        out.estimated_delivery_fee = fee
        results.append(out)

    results.sort(key=lambda k: k.distance_km or Decimal("999"))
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