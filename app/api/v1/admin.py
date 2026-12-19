import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.audit import record_audit
from app.core.database import get_db
from app.core.security import hash_password, require_roles, revoke_all_user_refresh_tokens
from app.domain.config import get_or_create_platform_config
from app.domain.dispatch import (
    DeferredJob,
    cancel_inflight_orders_on_kitchen_suspension,
    dispatch_next_delivery_offer,
    enqueue_deferred_jobs,
)
from app.domain.geo import is_fssai_valid, ist_today
from app.domain.notifications import create_notification, enqueue_push_deliveries
from app.integrations import ProviderError, get_storage_provider
from app.models import (
    AccountStatus,
    AuditLog,
    DeliveryAssignment,
    DeliveryOffer,
    DeliveryOfferStatus,
    DeliveryPartnerProfile,
    DocumentType,
    DocumentVerificationStatus,
    Kitchen,
    KitchenApplication,
    KitchenApplicationStatus,
    KitchenLedgerEntry,
    Locality,
    Notification,
    NotificationCategory,
    Order,
    OrderEvent,
    OrderStatus,
    PayoutStatus,
    Refund,
    RefundStatus,
    SupportTicket,
    TicketStatus,
    User,
    UserRole,
    VerificationDocument,
)
from app.schemas.bridges import (
    AdminKitchenApplicationItemOut,
    AuditLogOut,
    VerificationDocOut,
    VerificationDocSummaryOut,
)
from app.schemas.patch3 import (
    AdminDashboardOut,
    AdminUserCreateRequest,
    DocumentReviewRequest,
    KitchenComplianceItemOut,
    KitchenFssaiUpdateRequest,
    LocalityUpdate,
    PlatformConfigOut,
    PlatformConfigUpdate,
    UserStatusUpdateRequest,
)
from app.schemas.slice1 import (
    ApplicationDecisionRequest,
    ApplicationOut,
    LocalityCreate,
    LocalityOut,
    UserOut,
)

router = APIRouter(prefix="/admin", tags=["admin"])

REQUIRED_DOCS = {
    DocumentType.IDENTITY_PROOF,
    DocumentType.ADDRESS_PROOF,
    DocumentType.FSSAI_LICENCE,
    DocumentType.KITCHEN_PHOTO,
}

ALLOWED_ADMIN_DECISIONS: dict[KitchenApplicationStatus, set[KitchenApplicationStatus]] = {
    KitchenApplicationStatus.SUBMITTED: {
        KitchenApplicationStatus.UNDER_REVIEW,
        KitchenApplicationStatus.CORRECTION_REQUIRED,
        KitchenApplicationStatus.APPROVED,
        KitchenApplicationStatus.REJECTED,
    },
    KitchenApplicationStatus.UNDER_REVIEW: {
        KitchenApplicationStatus.CORRECTION_REQUIRED,
        KitchenApplicationStatus.APPROVED,
        KitchenApplicationStatus.REJECTED,
    },
}


# --- Operational Dashboard with Date & Locality Filters (FR-079) ---
@router.get("/dashboard", response_model=AdminDashboardOut)
async def get_dashboard(
    locality_id: uuid.UUID | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    _: User = Depends(require_roles(UserRole.ADMIN, UserRole.SUPPORT)),
    db: AsyncSession = Depends(get_db),
):
    orders_stmt = select(Order.status, func.count(Order.id)).group_by(Order.status)
    apps_stmt = select(func.count(KitchenApplication.id)).where(
        KitchenApplication.status.in_(
            [KitchenApplicationStatus.SUBMITTED, KitchenApplicationStatus.UNDER_REVIEW]
        )
    )
    kitchens_stmt = select(func.count(Kitchen.id)).where(
        Kitchen.application_status == KitchenApplicationStatus.APPROVED,
        Kitchen.is_active.is_(True),
    )
    ledger_stmt = select(func.coalesce(func.sum(KitchenLedgerEntry.net_amount), 0)).where(
        KitchenLedgerEntry.payout_status == PayoutStatus.PENDING
    )
    tickets_stmt = select(func.count(SupportTicket.id)).where(
        SupportTicket.status.in_([TicketStatus.OPEN, TicketStatus.IN_REVIEW])
    )
    refunds_stmt = select(func.count(Refund.id)).where(Refund.status == RefundStatus.INITIATED)

    if locality_id is not None:
        orders_stmt = orders_stmt.join(Kitchen, Order.kitchen_id == Kitchen.id).where(
            Kitchen.locality_id == locality_id
        )
        apps_stmt = apps_stmt.join(Kitchen, KitchenApplication.kitchen_id == Kitchen.id).where(
            Kitchen.locality_id == locality_id
        )
        kitchens_stmt = kitchens_stmt.where(Kitchen.locality_id == locality_id)
        ledger_stmt = ledger_stmt.join(Kitchen, KitchenLedgerEntry.kitchen_id == Kitchen.id).where(
            Kitchen.locality_id == locality_id
        )

    if date_from is not None:
        orders_stmt = orders_stmt.where(Order.service_date >= date_from)
    if date_to is not None:
        orders_stmt = orders_stmt.where(Order.service_date <= date_to)

    order_counts = (await db.execute(orders_stmt)).all()
    pending_apps = (await db.execute(apps_stmt)).scalar_one()
    active_kitchens = (await db.execute(kitchens_stmt)).scalar_one()
    online_partners = (
        await db.execute(
            select(func.count(DeliveryPartnerProfile.id)).where(DeliveryPartnerProfile.is_online.is_(True))
        )
    ).scalar_one()
    open_tickets = (await db.execute(tickets_stmt)).scalar_one()
    pending_refunds = (await db.execute(refunds_stmt)).scalar_one()
    pending_payable = (await db.execute(ledger_stmt)).scalar_one()

    return AdminDashboardOut(
        orders_by_status={status_val.value: int(cnt) for status_val, cnt in order_counts},
        pending_kitchen_applications=int(pending_apps),
        active_kitchens=int(active_kitchens),
        online_delivery_partners=int(online_partners),
        open_support_tickets=int(open_tickets),
        pending_refunds=int(pending_refunds),
        pending_ledger_payable=Decimal(str(pending_payable)),
    )


# --- Platform Configuration (NFR-016, FR-081, FR-095) ---
@router.get("/config", response_model=PlatformConfigOut)
async def get_platform_config(
    _: User = Depends(require_roles(UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
):
    cfg = await get_or_create_platform_config(db)
    await db.commit()
    return cfg


@router.patch("/config", response_model=PlatformConfigOut)
async def update_platform_config(
    body: PlatformConfigUpdate,
    admin: User = Depends(require_roles(UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
):
    cfg = await get_or_create_platform_config(db)
    updates = body.model_dump(exclude={"reason"}, exclude_none=True)
    if not updates:
        raise HTTPException(status_code=400, detail="No configuration fields provided to update")

    new_warn = updates.get("kitchen_incident_warn_limit", cfg.kitchen_incident_warn_limit)
    new_suspend = updates.get("kitchen_incident_suspend_limit", cfg.kitchen_incident_suspend_limit)
    if new_suspend <= new_warn:
        raise HTTPException(
            status_code=422,
            detail="kitchen_incident_suspend_limit must be greater than kitchen_incident_warn_limit",
        )

    changes: dict[str, dict[str, str]] = {}
    for field, value in updates.items():
        old_val = getattr(cfg, field)
        setattr(cfg, field, value)
        changes[field] = {"old": str(old_val), "new": str(value)}

    record_audit(
        db,
        actor=admin,
        action="platform_config.updated",
        target_type="platform_config",
        target_id=cfg.key,
        reason=body.reason,
        details=changes,
    )
    await db.commit()
    await db.refresh(cfg)
    return cfg


# --- Localities (FR-080) ---
@router.post("/localities", response_model=LocalityOut, status_code=status.HTTP_201_CREATED)
async def create_locality(
    body: LocalityCreate,
    admin: User = Depends(require_roles(UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
):
    locality = Locality(**body.model_dump())
    db.add(locality)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Locality already exists in this city") from exc

    record_audit(
        db,
        actor=admin,
        action="locality.created",
        target_type="locality",
        target_id=str(locality.id),
        details={"city": locality.city, "name": locality.name},
    )
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Locality already exists in this city") from exc

    await db.refresh(locality)
    return locality


@router.patch("/localities/{locality_id}", response_model=LocalityOut)
async def update_locality(
    locality_id: uuid.UUID,
    body: LocalityUpdate,
    admin: User = Depends(require_roles(UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
):
    locality = (await db.execute(select(Locality).where(Locality.id == locality_id))).scalar_one_or_none()
    if not locality:
        raise HTTPException(status_code=404, detail="Locality not found")

    updates = body.model_dump(exclude={"reason"}, exclude_none=True)
    for field, value in updates.items():
        setattr(locality, field, value)

    record_audit(
        db,
        actor=admin,
        action="locality.updated",
        target_type="locality",
        target_id=str(locality.id),
        reason=body.reason,
        details={k: str(v) for k, v in updates.items()},
    )
    await db.commit()
    await db.refresh(locality)
    return locality


@router.get("/localities", response_model=list[LocalityOut])
async def list_localities(
    include_inactive: bool = False,
    user: User = Depends(require_roles(UserRole.ADMIN, UserRole.KITCHEN, UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(Locality)
    if not (include_inactive and user.role == UserRole.ADMIN):
        stmt = stmt.where(Locality.is_active.is_(True))
    rows = (await db.execute(stmt)).scalars().all()
    return list(rows)


# --- User Provisioning & Account Moderation with Cascade (FR-003, FR-083) ---
@router.post("/users", response_model=UserOut, status_code=status.HTTP_201_CREATED)
async def provision_user(
    body: AdminUserCreateRequest,
    admin: User = Depends(require_roles(UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
):
    """FR-003: Provision delivery partner, support, or admin accounts."""
    if body.role not in (UserRole.DELIVERY, UserRole.SUPPORT, UserRole.ADMIN):
        raise HTTPException(
            status_code=400,
            detail="Admin provisioning is for delivery, support, or admin accounts",
        )
    if body.role == UserRole.DELIVERY and (not body.vehicle_type or not body.vehicle_number):
        raise HTTPException(
            status_code=422,
            detail="vehicle_type and vehicle_number are required for delivery partner accounts",
        )

    existing = (await db.execute(select(User).where(User.phone == body.phone))).scalar_one_or_none()
    if existing:
        raise HTTPException(status_code=409, detail="Phone number already registered")

    if body.email is not None:
        email_conflict = (await db.execute(select(User).where(User.email == body.email))).scalar_one_or_none()
        if email_conflict:
            raise HTTPException(status_code=409, detail="Email is already registered")

    new_user = User(
        role=body.role,
        full_name=body.full_name,
        phone=body.phone,
        email=body.email,
        password_hash=hash_password(body.password),
    )
    db.add(new_user)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Phone number or email is already registered") from exc

    if body.role == UserRole.DELIVERY and body.vehicle_type and body.vehicle_number:
        db.add(
            DeliveryPartnerProfile(
                user_id=new_user.id,
                vehicle_type=body.vehicle_type,
                vehicle_number=body.vehicle_number,
                is_online=False,
                current_lat=body.current_lat or Decimal("12.978400"),
                current_lng=body.current_lng or Decimal("77.640800"),
            )
        )

    record_audit(
        db,
        actor=admin,
        action="user.provisioned",
        target_type="user",
        target_id=str(new_user.id),
        details={"role": new_user.role.value, "phone": new_user.phone},
    )
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Phone number or email is already registered") from exc

    await db.refresh(new_user)
    return new_user


@router.get("/users", response_model=list[UserOut])
async def list_users(
    role: UserRole | None = None,
    status_filter: AccountStatus | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=200),
    _: User = Depends(require_roles(UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(User).order_by(User.created_at.desc()).limit(limit)
    if role:
        stmt = stmt.where(User.role == role)
    if status_filter:
        stmt = stmt.where(User.status == status_filter)
    rows = (await db.execute(stmt)).scalars().all()
    return list(rows)


@router.patch("/users/{user_id}/status", response_model=UserOut)
async def update_user_status(
    user_id: uuid.UUID,
    body: UserStatusUpdateRequest,
    request: Request,
    admin: User = Depends(require_roles(UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
):
    """FR-083: Cascade suspension to refresh tokens, kitchen (auto-cancelling pre-pickup orders), or active delivery runs."""
    if user_id == admin.id and body.status != AccountStatus.ACTIVE:
        raise HTTPException(status_code=400, detail="Admin cannot suspend or deactivate their own account")

    target = (await db.execute(select(User).where(User.id == user_id).with_for_update())).scalar_one_or_none()
    if not target:
        raise HTTPException(status_code=404, detail="User not found")

    old_status = target.status
    target.status = body.status
    audit_details: dict[str, Any] = {"old_status": old_status.value, "new_status": body.status.value}
    notifs: list[Notification] = []
    deferred_jobs: list[DeferredJob] = []
    refund_ids: list[str] = []
    now = datetime.now(UTC)

    if body.status != AccountStatus.ACTIVE:
        revoked_tokens = await revoke_all_user_refresh_tokens(db, user_id=target.id, now=now)
        audit_details["revoked_refresh_tokens"] = revoked_tokens

    if target.role == UserRole.DELIVERY and body.status != AccountStatus.ACTIVE:
        profile = (
            await db.execute(select(DeliveryPartnerProfile).where(DeliveryPartnerProfile.user_id == target.id))
        ).scalar_one_or_none()
        if profile:
            profile.is_online = False

        cfg = await get_or_create_platform_config(db)

        pending_offers = (
            await db.execute(
                select(DeliveryOffer)
                .where(
                    DeliveryOffer.partner_id == target.id,
                    DeliveryOffer.status == DeliveryOfferStatus.PENDING,
                )
                .with_for_update()
            )
        ).scalars().all()
        for offer in pending_offers:
            offer.status = DeliveryOfferStatus.EXPIRED
            offer.responded_at = now
            o_row = (
                await db.execute(select(Order).where(Order.id == offer.order_id).with_for_update())
            ).scalar_one_or_none()
            if o_row and o_row.status == OrderStatus.READY_FOR_PICKUP:
                await dispatch_next_delivery_offer(
                    db,
                    order=o_row,
                    cfg=cfg,
                    out_notifications=notifs,
                    out_deferred_jobs=deferred_jobs,
                )

        active_assignments = (
            await db.execute(
                select(DeliveryAssignment)
                .where(
                    DeliveryAssignment.partner_id == target.id,
                    DeliveryAssignment.delivered_at.is_(None),
                    DeliveryAssignment.failed_at.is_(None),
                )
                .with_for_update()
            )
        ).scalars().all()
        for assignment in active_assignments:
            order = (
                await db.execute(select(Order).where(Order.id == assignment.order_id).with_for_update())
            ).scalar_one()

            if order.status == OrderStatus.PARTNER_ASSIGNED:
                # Mark failed (preserving history; partial unique index allows reassignment)
                assignment.failed_at = now
                assignment.failure_reason = f"Delivery partner {body.status.value} before pickup: {body.reason}"
                await db.flush()
                order.status = OrderStatus.READY_FOR_PICKUP
                db.add(
                    OrderEvent(
                        order_id=order.id,
                        status=OrderStatus.READY_FOR_PICKUP,
                        actor_id=admin.id,
                        actor_role=admin.role.value,
                        note=f"Assigned partner {body.status.value} before pickup; re-queued for dispatch",
                    )
                )
                await dispatch_next_delivery_offer(
                    db,
                    order=order,
                    cfg=cfg,
                    out_notifications=notifs,
                    out_deferred_jobs=deferred_jobs,
                )
                audit_details["requeued_order_id"] = str(order.id)
            elif order.status == OrderStatus.PICKED_UP:
                assignment.failed_at = now
                assignment.failure_reason = f"Delivery partner {body.status.value}: {body.reason}"
                order.status = OrderStatus.UNDELIVERABLE
                order.failure_reason = f"Assigned delivery partner {body.status.value} mid-delivery: {body.reason}"
                db.add(
                    OrderEvent(
                        order_id=order.id,
                        status=OrderStatus.UNDELIVERABLE,
                        actor_id=admin.id,
                        actor_role=admin.role.value,
                        note=f"Order escalated to undeliverable after partner {body.status.value} mid-delivery",
                    )
                )
                notifs.append(
                    await create_notification(
                        db,
                        user_id=order.customer_id,
                        category=NotificationCategory.DELIVERY,
                        title=f"Delivery update on {order.order_code}",
                        body="There was an operational issue with your delivery. Support is reviewing your order.",
                        entity_type="order",
                        entity_id=str(order.id),
                        is_transactional=True,
                    )
                )
                audit_details["escalated_order_id"] = str(order.id)

    if target.role == UserRole.KITCHEN and body.status != AccountStatus.ACTIVE:
        kitchen = (
            await db.execute(select(Kitchen).where(Kitchen.owner_id == target.id).with_for_update())
        ).scalar_one_or_none()
        if kitchen:
            kitchen.is_active = False
            kitchen.is_open = False
            cancelled_ids, transit_ids = await cancel_inflight_orders_on_kitchen_suspension(
                db,
                kitchen_id=kitchen.id,
                reason=f"Owner account {body.status.value}: {body.reason}",
                actor=admin,
                out_notifications=notifs,
                out_refund_ids=refund_ids,
            )
            audit_details["cascaded_kitchen_id"] = str(kitchen.id)
            audit_details["cancelled_order_ids"] = cancelled_ids
            audit_details["active_delivery_order_ids"] = transit_ids

    record_audit(
        db,
        actor=admin,
        action=f"user.status_{body.status.value}",
        target_type="user",
        target_id=str(target.id),
        reason=body.reason,
        details=audit_details,
    )
    await db.commit()
    for rid in refund_ids:
        await request.app.state.arq.enqueue_job("process_refund", rid)
    await enqueue_deferred_jobs(request.app.state.arq, deferred_jobs)
    await enqueue_push_deliveries(request.app.state.arq, notifs)
    await db.refresh(target)
    return target


# --- Kitchen Onboarding, Document Verification & FSSAI Compliance (FR-012, NFR-018) ---
@router.get("/kitchen-applications/{application_id}/documents", response_model=list[VerificationDocOut])
async def view_application_documents(
    application_id: uuid.UUID,
    admin: User = Depends(require_roles(UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
):
    """FR-012: Sole admin endpoint exposing file_key, document_number & signed download_url, with mandatory audit log."""
    app_rec = (
        await db.execute(
            select(KitchenApplication)
            .where(KitchenApplication.id == application_id)
            .options(selectinload(KitchenApplication.documents))
        )
    ).scalar_one_or_none()
    if not app_rec:
        raise HTTPException(status_code=404, detail="Application not found")

    record_audit(
        db,
        actor=admin,
        action="verification_documents.viewed",
        target_type="kitchen_application",
        target_id=str(app_rec.id),
        details={"doc_count": len(app_rec.documents)},
    )
    await db.commit()

    storage = get_storage_provider()
    docs_out: list[VerificationDocOut] = []
    for doc in app_rec.documents:
        try:
            signed_url: str | None = storage.create_presigned_download(file_key=doc.file_key)
        except ProviderError:
            signed_url = None
        docs_out.append(
            VerificationDocOut.model_validate(doc).model_copy(update={"download_url": signed_url})
        )
    return docs_out


@router.post("/documents/{document_id}/review", response_model=VerificationDocOut)
async def review_verification_document(
    document_id: uuid.UUID,
    body: DocumentReviewRequest,
    admin: User = Depends(require_roles(UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
):
    """FR-012: Verify or reject an individual onboarding document."""
    if body.status not in (DocumentVerificationStatus.VERIFIED, DocumentVerificationStatus.REJECTED):
        raise HTTPException(status_code=400, detail="Document review status must be 'verified' or 'rejected'")

    doc = (
        await db.execute(select(VerificationDocument).where(VerificationDocument.id == document_id).with_for_update())
    ).scalar_one_or_none()
    if not doc:
        raise HTTPException(status_code=404, detail="Verification document not found")

    doc.verification_status = body.status
    doc.reviewed_by = admin.id
    doc.reviewed_at = datetime.now(UTC)

    record_audit(
        db,
        actor=admin,
        action=f"verification_document.{body.status.value}",
        target_type="verification_document",
        target_id=str(doc.id),
        reason=body.reason,
        details={"application_id": str(doc.application_id), "doc_type": doc.doc_type.value},
    )
    await db.commit()
    await db.refresh(doc)
    return doc


@router.post("/kitchen-applications/{application_id}/decision", response_model=ApplicationOut)
async def decide_kitchen_application(
    application_id: uuid.UUID,
    body: ApplicationDecisionRequest,
    request: Request,
    admin: User = Depends(require_roles(UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
):
    app_record = (
        await db.execute(
            select(KitchenApplication)
            .where(KitchenApplication.id == application_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if not app_record:
        raise HTTPException(status_code=404, detail="Application not found")

    allowed = ALLOWED_ADMIN_DECISIONS.get(app_record.status, set())
    if body.status not in allowed:
        raise HTTPException(
            status_code=409,
            detail=f"Cannot transition application from '{app_record.status.value}' to '{body.status.value}'",
        )

    kitchen = (
        await db.execute(select(Kitchen).where(Kitchen.id == app_record.kitchen_id).with_for_update())
    ).scalar_one()

    if body.status == KitchenApplicationStatus.APPROVED:
        docs = (
            await db.execute(
                select(VerificationDocument).where(
                    VerificationDocument.application_id == app_record.id
                )
            )
        ).scalars().all()
        verified_doc_types = {
            d.doc_type for d in docs if d.verification_status == DocumentVerificationStatus.VERIFIED
        }
        missing_or_unverified = REQUIRED_DOCS - verified_doc_types
        if missing_or_unverified:
            raise HTTPException(
                status_code=422,
                detail=(
                    "Cannot approve application until all mandatory documents are verified: "
                    f"{sorted(d.value for d in missing_or_unverified)}"
                ),
            )

        fssai_docs = [
            d for d in docs
            if d.doc_type == DocumentType.FSSAI_LICENCE
            and d.verification_status == DocumentVerificationStatus.VERIFIED
        ]
        if not fssai_docs or any(not is_fssai_valid(d.valid_until) for d in fssai_docs):
            raise HTTPException(
                status_code=422,
                detail="Cannot approve kitchen without a valid, non-expired FSSAI licence date",
            )
        # NFR-018: Always overwrite from verified FSSAI document; never trust owner-entered dates
        kitchen.fssai_valid_until = max(d.valid_until for d in fssai_docs if d.valid_until is not None)
        if not is_fssai_valid(kitchen.fssai_valid_until):
            raise HTTPException(
                status_code=422,
                detail="Cannot approve kitchen with an expired FSSAI registration/licence",
            )

    app_record.status = body.status
    app_record.review_note = body.reason
    app_record.reviewer_id = admin.id
    app_record.decided_at = datetime.now(UTC)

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
    notif = await create_notification(
        db,
        user_id=kitchen.owner_id,
        category=NotificationCategory.KITCHEN,
        title=f"Kitchen application {body.status.value.replace('_', ' ')}",
        body=body.reason,
        entity_type="kitchen_application",
        entity_id=str(app_record.id),
        is_transactional=True,
    )
    await db.commit()
    await enqueue_push_deliveries(request.app.state.arq, [notif])
    await db.refresh(app_record)
    return app_record


@router.get("/kitchens/compliance-review", response_model=list[KitchenComplianceItemOut])
async def list_kitchens_needing_fssai_review(
    expiring_within_days: int = Query(default=30, ge=0, le=365),
    _: User = Depends(require_roles(UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
):
    """NFR-018: List approved kitchens with missing, expired, or soon-expiring FSSAI dates."""
    today = ist_today()
    soon_cutoff = today + timedelta(days=expiring_within_days)
    rows = (
        await db.execute(
            select(Kitchen, User)
            .join(User, Kitchen.owner_id == User.id)
            .where(Kitchen.application_status == KitchenApplicationStatus.APPROVED)
            .order_by(Kitchen.fssai_valid_until.asc().nullsfirst())
        )
    ).all()

    out: list[KitchenComplianceItemOut] = []
    for kitchen, owner in rows:
        if kitchen.fssai_valid_until is None:
            issue = "missing_fssai_valid_until"
        elif kitchen.fssai_valid_until < today:
            issue = "expired"
        elif kitchen.fssai_valid_until <= soon_cutoff:
            issue = "expiring_soon"
        else:
            continue
        out.append(
            KitchenComplianceItemOut(
                kitchen_id=kitchen.id,
                kitchen_name=kitchen.name,
                owner_name=owner.full_name,
                owner_phone=owner.phone,
                is_active=kitchen.is_active,
                fssai_number=kitchen.fssai_number,
                fssai_category=kitchen.fssai_category,
                fssai_valid_until=kitchen.fssai_valid_until,
                compliance_issue=issue,
            )
        )
    return out


@router.patch("/kitchens/{kitchen_id}/fssai")
async def update_kitchen_fssai_compliance(
    kitchen_id: uuid.UUID,
    body: KitchenFssaiUpdateRequest,
    admin: User = Depends(require_roles(UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
):
    """NFR-018: Audited admin update of verified FSSAI metadata after document review."""
    if not is_fssai_valid(body.fssai_valid_until):
        raise HTTPException(status_code=422, detail="fssai_valid_until must be today or a future IST date")

    kitchen = (
        await db.execute(select(Kitchen).where(Kitchen.id == kitchen_id).with_for_update())
    ).scalar_one_or_none()
    if not kitchen:
        raise HTTPException(status_code=404, detail="Kitchen not found")

    old_date = kitchen.fssai_valid_until
    if body.fssai_number is not None:
        kitchen.fssai_number = body.fssai_number
    if body.fssai_category is not None:
        kitchen.fssai_category = body.fssai_category
    kitchen.fssai_valid_until = body.fssai_valid_until

    record_audit(
        db,
        actor=admin,
        action="kitchen.fssai_updated",
        target_type="kitchen",
        target_id=str(kitchen.id),
        reason=body.reason,
        details={
            "old_valid_until": old_date.isoformat() if old_date else None,
            "new_valid_until": body.fssai_valid_until.isoformat(),
        },
    )
    await db.commit()
    return {
        "kitchen_id": str(kitchen.id),
        "fssai_number": kitchen.fssai_number,
        "fssai_category": kitchen.fssai_category,
        "fssai_valid_until": kitchen.fssai_valid_until.isoformat(),
    }


@router.post("/kitchens/{kitchen_id}/suspend")
async def suspend_or_reinstate_kitchen(
    kitchen_id: uuid.UUID,
    is_active: bool,
    request: Request,
    reason: str = Query(..., min_length=3, max_length=500),
    admin: User = Depends(require_roles(UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
):
    kitchen = (
        await db.execute(select(Kitchen).where(Kitchen.id == kitchen_id).with_for_update())
    ).scalar_one_or_none()
    if not kitchen:
        raise HTTPException(status_code=404, detail="Kitchen not found")

    cancelled_ids: list[str] = []
    transit_ids: list[str] = []
    notifs: list[Notification] = []
    refund_ids: list[str] = []

    if is_active:
        if kitchen.application_status != KitchenApplicationStatus.APPROVED:
            raise HTTPException(
                status_code=409,
                detail=f"Cannot activate kitchen with application status '{kitchen.application_status.value}'",
            )
        owner = (await db.execute(select(User).where(User.id == kitchen.owner_id))).scalar_one()
        if owner.status != AccountStatus.ACTIVE:
            raise HTTPException(
                status_code=409,
                detail=f"Cannot reinstate kitchen while owner account is '{owner.status.value}'",
            )
        if not is_fssai_valid(kitchen.fssai_valid_until):
            raise HTTPException(
                status_code=422,
                detail="Cannot reinstate kitchen with an expired FSSAI licence",
            )
        kitchen.penalty_reset_at = datetime.now(UTC)

    kitchen.is_active = is_active
    if not is_active:
        kitchen.is_open = False
        cancelled_ids, transit_ids = await cancel_inflight_orders_on_kitchen_suspension(
            db,
            kitchen_id=kitchen.id,
            reason=reason,
            actor=admin,
            out_notifications=notifs,
            out_refund_ids=refund_ids,
        )

    record_audit(
        db,
        actor=admin,
        action="kitchen.reinstated" if is_active else "kitchen.suspended",
        target_type="kitchen",
        target_id=str(kitchen.id),
        reason=reason,
        details=(
            {
                "cancelled_order_ids": cancelled_ids,
                "active_delivery_order_ids": transit_ids,
            }
            if not is_active
            else {}
        ),
    )
    await db.commit()
    for rid in refund_ids:
        await request.app.state.arq.enqueue_job("process_refund", rid)
    await enqueue_push_deliveries(request.app.state.arq, notifs)

    return {
        "kitchen_id": str(kitchen.id),
        "is_active": kitchen.is_active,
        "cancelled_order_ids": cancelled_ids,
        "active_delivery_order_ids": transit_ids,
    }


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
            documents=[VerificationDocSummaryOut.model_validate(d) for d in app_rec.documents],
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