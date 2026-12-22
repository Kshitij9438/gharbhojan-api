import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.core.database import get_db
from app.core.security import require_roles
from app.domain.geo import haversine_km
from app.models import (
    DocumentType,
    Kitchen,
    KitchenApplication,
    KitchenApplicationStatus,
    Locality,
    MenuItem,
    User,
    UserRole,
    VerificationDocument,
)
from app.schemas.bridges import KitchenMeOut, KitchenOwnerProfileOut, VerificationDocOut
from app.schemas.patch3 import KitchenProfileUpdate, MenuItemUpdate
from app.schemas.slice1 import (
    ApplicationOut,
    DocumentUploadRequest,
    KitchenCreateRequest,
    KitchenOpsUpdate,
    MenuItemCreate,
    MenuItemOut,
)

router = APIRouter(prefix="/kitchen", tags=["kitchen"])

REQUIRED_DOCS = {
    DocumentType.IDENTITY_PROOF,
    DocumentType.ADDRESS_PROOF,
    DocumentType.FSSAI_LICENCE,
    DocumentType.KITCHEN_PHOTO,
}


async def _get_owner_kitchen(db: AsyncSession, owner_id: uuid.UUID) -> Kitchen:
    kitchen = (await db.execute(select(Kitchen).where(Kitchen.owner_id == owner_id))).scalar_one_or_none()
    if not kitchen:
        raise HTTPException(status_code=404, detail="Kitchen profile not created yet")
    return kitchen


@router.post("/application", response_model=ApplicationOut, status_code=status.HTTP_201_CREATED)
async def create_kitchen_draft(
    body: KitchenCreateRequest,
    user: User = Depends(require_roles(UserRole.KITCHEN)),
    db: AsyncSession = Depends(get_db),
):
    existing = (await db.execute(select(Kitchen).where(Kitchen.owner_id == user.id))).scalar_one_or_none()
    if existing:
        raise HTTPException(status_code=409, detail="One kitchen per owner account is allowed in MVP")

    locality = (await db.execute(select(Locality).where(Locality.id == body.locality_id))).scalar_one_or_none()
    if not locality or not locality.is_active:
        raise HTTPException(status_code=400, detail="Locality is not active or does not exist")

    dist_from_center = haversine_km(
        float(body.latitude),
        float(body.longitude),
        float(locality.center_lat),
        float(locality.center_lng),
    )
    if dist_from_center > float(locality.service_radius_km):
        raise HTTPException(
            status_code=400,
            detail=f"Kitchen coordinates are outside the selected locality's {locality.service_radius_km} km boundary",
        )

    kitchen = Kitchen(
        owner_id=user.id,
        application_status=KitchenApplicationStatus.DRAFT,
        is_active=False,
        is_open=False,
        **body.model_dump(),
    )
    db.add(kitchen)
    await db.flush()

    app_record = KitchenApplication(kitchen_id=kitchen.id, status=KitchenApplicationStatus.DRAFT)
    db.add(app_record)
    await db.commit()
    await db.refresh(app_record)
    return app_record


@router.post("/application/documents", status_code=status.HTTP_201_CREATED)
async def attach_document(
    body: DocumentUploadRequest,
    user: User = Depends(require_roles(UserRole.KITCHEN)),
    db: AsyncSession = Depends(get_db),
):
    kitchen = await _get_owner_kitchen(db, user.id)
    app_record = (
        await db.execute(
            select(KitchenApplication)
            .where(KitchenApplication.kitchen_id == kitchen.id)
            .order_by(KitchenApplication.created_at.desc())
        )
    ).scalars().first()
    if not app_record:
        raise HTTPException(status_code=404, detail="Kitchen application not found")

    if app_record.status not in (
        KitchenApplicationStatus.DRAFT,
        KitchenApplicationStatus.CORRECTION_REQUIRED,
    ):
        raise HTTPException(
            status_code=409,
            detail=f"Cannot attach documents to application in status '{app_record.status.value}'",
        )

    file_key = body.file_key.strip().lstrip("/")
    if not file_key or ".." in file_key.split("/") or "\\" in file_key:
        raise HTTPException(status_code=422, detail="Invalid document file_key")
    owner_prefix = f"private/verification/{user.id}/"
    if file_key.startswith("private/verification/") and not file_key.startswith(owner_prefix):
        raise HTTPException(status_code=403, detail="Cannot reference another user's verification document")
    if settings.storage_provider == "s3" and not file_key.startswith(owner_prefix):
        raise HTTPException(
            status_code=403,
            detail="file_key must come from POST /api/v1/uploads/presign for your account",
        )

    payload = body.model_dump()
    payload["file_key"] = file_key
    doc = VerificationDocument(application_id=app_record.id, **payload)
    db.add(doc)
    await db.commit()
    return {"id": str(doc.id), "doc_type": doc.doc_type.value, "status": doc.verification_status.value}


@router.post("/application/submit", response_model=ApplicationOut)
async def submit_application(
    user: User = Depends(require_roles(UserRole.KITCHEN)),
    db: AsyncSession = Depends(get_db),
):
    kitchen = await _get_owner_kitchen(db, user.id)
    app_record = (
        await db.execute(
            select(KitchenApplication)
            .where(KitchenApplication.kitchen_id == kitchen.id)
            .order_by(KitchenApplication.created_at.desc())
        )
    ).scalars().first()
    if not app_record:
        raise HTTPException(status_code=404, detail="Kitchen application not found")

    if app_record.status not in (
        KitchenApplicationStatus.DRAFT,
        KitchenApplicationStatus.CORRECTION_REQUIRED,
    ):
        raise HTTPException(status_code=409, detail=f"Cannot submit application from status '{app_record.status.value}'")

    docs = (
        await db.execute(
            select(VerificationDocument.doc_type).where(VerificationDocument.application_id == app_record.id)
        )
    ).scalars().all()
    missing = REQUIRED_DOCS - set(docs)
    if missing:
        raise HTTPException(
            status_code=422,
            detail=f"Missing mandatory verification documents: {sorted(d.value for d in missing)}",
        )

    now = datetime.now(UTC)
    app_record.status = KitchenApplicationStatus.SUBMITTED
    app_record.submitted_at = now
    kitchen.application_status = KitchenApplicationStatus.SUBMITTED
    await db.commit()
    await db.refresh(app_record)
    return app_record


@router.patch("/ops")
async def update_ops(
    body: KitchenOpsUpdate,
    user: User = Depends(require_roles(UserRole.KITCHEN)),
    db: AsyncSession = Depends(get_db),
):
    kitchen = await _get_owner_kitchen(db, user.id)
    if kitchen.application_status != KitchenApplicationStatus.APPROVED or not kitchen.is_active:
        raise HTTPException(status_code=403, detail="Kitchen must be approved and active before managing operations")

    for field, value in body.model_dump(exclude_none=True).items():
        setattr(kitchen, field, value)
    await db.commit()
    return {"kitchen_id": str(kitchen.id), "is_open": kitchen.is_open, "daily_capacity": kitchen.daily_capacity}


@router.post("/menu", response_model=MenuItemOut, status_code=status.HTTP_201_CREATED)
async def create_menu_item(
    body: MenuItemCreate,
    user: User = Depends(require_roles(UserRole.KITCHEN)),
    db: AsyncSession = Depends(get_db),
):
    kitchen = await _get_owner_kitchen(db, user.id)
    if kitchen.application_status != KitchenApplicationStatus.APPROVED:
        raise HTTPException(status_code=403, detail="Only approved kitchens can publish menu items")

    item = MenuItem(kitchen_id=kitchen.id, **body.model_dump())
    db.add(item)
    await db.commit()
    await db.refresh(item)
    return item


@router.patch("/menu/{item_id}/availability", response_model=MenuItemOut)
async def toggle_menu_item_availability(
    item_id: uuid.UUID,
    is_available: bool,
    user: User = Depends(require_roles(UserRole.KITCHEN)),
    db: AsyncSession = Depends(get_db),
):
    kitchen = await _get_owner_kitchen(db, user.id)
    item = (
        await db.execute(
            select(MenuItem).where(MenuItem.id == item_id, MenuItem.kitchen_id == kitchen.id)
        )
    ).scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="Menu item not found")

    item.is_available = is_available
    await db.commit()
    await db.refresh(item)
    return item


@router.get("/me", response_model=KitchenMeOut)
async def get_my_kitchen(
    user: User = Depends(require_roles(UserRole.KITCHEN)),
    db: AsyncSession = Depends(get_db),
):
    kitchen = (await db.execute(select(Kitchen).where(Kitchen.owner_id == user.id))).scalar_one_or_none()
    if not kitchen:
        return KitchenMeOut(kitchen=None, latest_application=None, documents=[], menu_items=[])

    latest_app = (
        await db.execute(
            select(KitchenApplication)
            .where(KitchenApplication.kitchen_id == kitchen.id)
            .options(selectinload(KitchenApplication.documents))
            .order_by(KitchenApplication.created_at.desc())
        )
    ).scalars().first()

    menu_items = (
        await db.execute(
            select(MenuItem)
            .where(MenuItem.kitchen_id == kitchen.id, MenuItem.is_active.is_(True))
            .order_by(MenuItem.created_at.desc())
        )
    ).scalars().all()

    return KitchenMeOut(
        kitchen=KitchenOwnerProfileOut.model_validate(kitchen),
        latest_application=ApplicationOut.model_validate(latest_app) if latest_app else None,
        documents=[VerificationDocOut.model_validate(d) for d in (latest_app.documents if latest_app else [])],
        menu_items=[MenuItemOut.model_validate(m) for m in menu_items],
    )


@router.patch("/profile", response_model=KitchenOwnerProfileOut)
async def update_kitchen_profile(
    body: KitchenProfileUpdate,
    user: User = Depends(require_roles(UserRole.KITCHEN)),
    db: AsyncSession = Depends(get_db),
):
    """FR-014: Edit kitchen storefront metadata."""
    kitchen = await _get_owner_kitchen(db, user.id)
    for field, value in body.model_dump(exclude_unset=True).items():
        setattr(kitchen, field, value)
    await db.commit()
    await db.refresh(kitchen)
    return kitchen


@router.patch("/menu/{item_id}", response_model=MenuItemOut)
async def update_menu_item(
    item_id: uuid.UUID,
    body: MenuItemUpdate,
    user: User = Depends(require_roles(UserRole.KITCHEN)),
    db: AsyncSession = Depends(get_db),
):
    """FR-015: Edit menu item details (existing order snapshots remain untouched)."""
    kitchen = await _get_owner_kitchen(db, user.id)
    item = (
        await db.execute(
            select(MenuItem).where(
                MenuItem.id == item_id,
                MenuItem.kitchen_id == kitchen.id,
                MenuItem.is_active.is_(True),
            )
        )
    ).scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="Menu item not found")

    for field, value in body.model_dump(exclude_unset=True).items():
        setattr(item, field, value)
    await db.commit()
    await db.refresh(item)
    return item


@router.delete("/menu/{item_id}", status_code=status.HTTP_204_NO_CONTENT)
async def deactivate_menu_item(
    item_id: uuid.UUID,
    user: User = Depends(require_roles(UserRole.KITCHEN)),
    db: AsyncSession = Depends(get_db),
):
    """FR-015: Soft-deactivate a menu item to preserve historical order integrity."""
    kitchen = await _get_owner_kitchen(db, user.id)
    item = (
        await db.execute(
            select(MenuItem).where(
                MenuItem.id == item_id,
                MenuItem.kitchen_id == kitchen.id,
                MenuItem.is_active.is_(True),
            )
        )
    ).scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="Menu item not found")

    item.is_active = False
    item.is_available = False
    await db.commit()