from datetime import datetime, timezone
import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_audit
from app.core.database import get_db
from app.core.security import require_roles
from app.models import (
    Kitchen,
    KitchenApplication,
    KitchenApplicationStatus,
    Locality,
    User,
    UserRole,
    AuditLog,
)
from app.schemas.slice1 import (
    ApplicationDecisionRequest,
    ApplicationOut,
    LocalityCreate,
    LocalityOut,
)
from fastapi import Query 

from sqlalchemy.orm import selectinload 

from app.schemas.bridges import AdminKitchenApplicationItemOut, AuditLogOut, VerificationDocOut 

router = APIRouter(prefix="/admin", tags=["admin"])


@router.post("/localities", response_model=LocalityOut, status_code=status.HTTP_201_CREATED)
async def create_locality(
    body: LocalityCreate,
    admin: User = Depends(require_roles(UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
):
    locality = Locality(**body.model_dump())
    db.add(locality)
    await db.flush()
    record_audit(
        db,
        actor=admin,
        action="locality.created",
        target_type="locality",
        target_id=str(locality.id),
        details={"city": locality.city, "name": locality.name},
    )
    await db.commit()
    await db.refresh(locality)
    return locality


@router.get("/localities", response_model=list[LocalityOut])
async def list_localities(
    _: User = Depends(require_roles(UserRole.ADMIN, UserRole.KITCHEN, UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
):
    rows = (await db.execute(select(Locality).where(Locality.is_active.is_(True)))).scalars().all()
    return list(rows)


@router.post("/kitchen-applications/{application_id}/decision", response_model=ApplicationOut)
async def decide_kitchen_application(
    application_id: uuid.UUID,
    body: ApplicationDecisionRequest,
    admin: User = Depends(require_roles(UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
):
    if body.status not in (
        KitchenApplicationStatus.UNDER_REVIEW,
        KitchenApplicationStatus.CORRECTION_REQUIRED,
        KitchenApplicationStatus.APPROVED,
        KitchenApplicationStatus.REJECTED,
    ):
        raise HTTPException(status_code=400, detail="Invalid review decision status")

    app_record = (
        await db.execute(select(KitchenApplication).where(KitchenApplication.id == application_id))
    ).scalar_one_or_none()
    if not app_record:
        raise HTTPException(status_code=404, detail="Application not found")

    kitchen = (await db.execute(select(Kitchen).where(Kitchen.id == app_record.kitchen_id))).scalar_one()

    app_record.status = body.status
    app_record.review_note = body.reason
    app_record.reviewer_id = admin.id
    app_record.decided_at = datetime.now(timezone.utc)

    kitchen.application_status = body.status
    kitchen.is_active = body.status == KitchenApplicationStatus.APPROVED
    if body.status != KitchenApplicationStatus.APPROVED:
        kitchen.is_open = False

    record_audit(
        db,
        actor=admin,
        action=f"kitchen_application.{body.status.value}",
        target_type="kitchen_application",
        target_id=str(app_record.id),
        reason=body.reason,
        details={"kitchen_id": str(kitchen.id)},
    )
    await db.commit()
    await db.refresh(app_record)
    return app_record


@router.post("/kitchens/{kitchen_id}/suspend")
async def suspend_or_reinstate_kitchen(
    kitchen_id: uuid.UUID,
    is_active: bool,
    reason: str,
    admin: User = Depends(require_roles(UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
):
    kitchen = (await db.execute(select(Kitchen).where(Kitchen.id == kitchen_id))).scalar_one_or_none()
    if not kitchen:
        raise HTTPException(status_code=404, detail="Kitchen not found")

    kitchen.is_active = is_active
    if not is_active:
        kitchen.is_open = False

    record_audit(
        db,
        actor=admin,
        action="kitchen.reinstated" if is_active else "kitchen.suspended",
        target_type="kitchen",
        target_id=str(kitchen.id),
        reason=reason,
    )
    await db.commit()
    return {"kitchen_id": str(kitchen.id), "is_active": kitchen.is_active}

@router.get("/kitchen-applications", response_model=list[AdminKitchenApplicationItemOut])
async def list_kitchen_applications(
    status_filter: KitchenApplicationStatus | None = Query(default=None, alias="status"),
    _: User = Depends(require_roles(UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
):
    stmt = (
        select(KitchenApplication, Kitchen, User)
        .join(Kitchen, KitchenApplication.kitchen_id == Kitchen.id)
        .join(User, Kitchen.owner_id == User.id)
        .options(selectinload(KitchenApplication.documents))
        .order_by(KitchenApplication.created_at.desc())
    )
    if status_filter is not None:
        stmt = stmt.where(KitchenApplication.status == status_filter)

    rows = (await db.execute(stmt)).all()
    return [
        AdminKitchenApplicationItemOut(
            application_id=app_rec.id,
            kitchen_id=kitchen.id,
            kitchen_name=kitchen.name,
            owner_name=owner.full_name,
            owner_phone=owner.phone,
            area=kitchen.area,
            city=kitchen.city,
            cuisines=kitchen.cuisines,
            fssai_number=kitchen.fssai_number,
            fssai_category=kitchen.fssai_category,
            status=app_rec.status,
            submitted_at=app_rec.submitted_at,
            review_note=app_rec.review_note,
            decided_at=app_rec.decided_at,
            documents=[VerificationDocOut.model_validate(d) for d in app_rec.documents],
        )
        for app_rec, kitchen, owner in rows
    ]


@router.get("/audit-logs", response_model=list[AuditLogOut])
async def list_audit_logs(
    action: str | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    _: User = Depends(require_roles(UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(AuditLog).order_by(AuditLog.created_at.desc()).limit(limit)
    if action:
        stmt = stmt.where(AuditLog.action == action)
    if target_type:
        stmt = stmt.where(AuditLog.target_type == target_type)
    if target_id:
        stmt = stmt.where(AuditLog.target_id == target_id)

    rows = (await db.execute(stmt)).scalars().all()
    return list(rows)