import uuid
from datetime import UTC, datetime
from typing import Any, cast

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import get_current_user
from app.models import Notification, User, UserDeviceToken
from app.schemas.patch3 import DeviceTokenCreate, DeviceTokenOut, NotificationOut

router = APIRouter(prefix="/notifications", tags=["notifications"])


@router.post("/devices", response_model=DeviceTokenOut, status_code=status.HTTP_201_CREATED)
async def register_device_token(
    body: DeviceTokenCreate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    existing = (
        await db.execute(select(UserDeviceToken).where(UserDeviceToken.token == body.token))
    ).scalar_one_or_none()
    if existing:
        existing.user_id = user.id
        existing.platform = body.platform
        existing.is_active = True
        await db.commit()
        await db.refresh(existing)
        return existing

    rec = UserDeviceToken(user_id=user.id, platform=body.platform, token=body.token, is_active=True)
    db.add(rec)
    await db.commit()
    await db.refresh(rec)
    return rec


@router.get("/devices", response_model=list[DeviceTokenOut])
async def list_my_devices(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    rows = (
        await db.execute(
            select(UserDeviceToken).where(
                UserDeviceToken.user_id == user.id, UserDeviceToken.is_active.is_(True)
            )
        )
    ).scalars().all()
    return list(rows)


@router.delete("/devices/{device_id}", status_code=status.HTTP_204_NO_CONTENT)
async def deactivate_device_token(
    device_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    rec = (
        await db.execute(
            select(UserDeviceToken).where(
                UserDeviceToken.id == device_id, UserDeviceToken.user_id == user.id
            )
        )
    ).scalar_one_or_none()
    if not rec:
        raise HTTPException(status_code=404, detail="Device token not found")
    rec.is_active = False
    await db.commit()


@router.get("", response_model=list[NotificationOut])
async def list_my_notifications(
    unread_only: bool = False,
    limit: int = Query(default=50, ge=1, le=100),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    stmt = (
        select(Notification)
        .where(Notification.user_id == user.id)
        .order_by(Notification.created_at.desc())
        .limit(limit)
    )
    if unread_only:
        stmt = stmt.where(Notification.is_read.is_(False))
    rows = (await db.execute(stmt)).scalars().all()
    return list(rows)


@router.post("/{notification_id}/read", response_model=NotificationOut)
async def mark_notification_read(
    notification_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    notif = (
        await db.execute(
            select(Notification).where(Notification.id == notification_id, Notification.user_id == user.id)
        )
    ).scalar_one_or_none()
    if not notif:
        raise HTTPException(status_code=404, detail="Notification not found")

    if not notif.is_read:
        notif.is_read = True
        notif.read_at = datetime.now(UTC)
        await db.commit()
        await db.refresh(notif)
    return notif


@router.post("/read-all")
async def mark_all_read(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    now = datetime.now(UTC)
    res = cast(
        CursorResult[Any],
        await db.execute(
            update(Notification)
            .where(Notification.user_id == user.id, Notification.is_read.is_(False))
            .values(is_read=True, read_at=now)
        ),
    )
    await db.commit()
    return {"marked_read": res.rowcount}