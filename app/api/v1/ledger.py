import uuid
from datetime import UTC, datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_audit
from app.core.database import get_db
from app.core.security import require_roles
from app.models import (
    Kitchen,
    KitchenLedgerEntry,
    KitchenPayout,
    LedgerEntryType,
    PayoutStatus,
    User,
    UserRole,
)
from app.schemas.patch3 import LedgerAdjustmentRequest
from app.schemas.slice4 import (
    KitchenEarningsSummaryOut,
    LedgerEntryOut,
    PlatformFeeChargeRequest,
    SettlePayoutRequest,
)

router = APIRouter(prefix="/ledger", tags=["ledger"])


async def _build_summary(db: AsyncSession, kitchen_id: uuid.UUID) -> KitchenEarningsSummaryOut:
    entries = (
        await db.execute(
            select(KitchenLedgerEntry)
            .where(KitchenLedgerEntry.kitchen_id == kitchen_id)
            .order_by(KitchenLedgerEntry.created_at.desc())
        )
    ).scalars().all()

    order_gross = sum((e.gross_amount for e in entries if e.entry_type == LedgerEntryType.ORDER_PAYOUT), Decimal("0.00"))
    meal_plan_gross = sum(
        (e.gross_amount for e in entries if e.entry_type == LedgerEntryType.CUSTOMER_MEAL_SUBSCRIPTION),
        Decimal("0.00"),
    )
    commission = sum((e.commission_amount for e in entries), Decimal("0.00"))
    adjustments = sum((e.adjustment_amount for e in entries), Decimal("0.00"))
    platform_fees = sum(
        (abs(e.net_amount) for e in entries if e.entry_type == LedgerEntryType.KITCHEN_PLATFORM_FEE),
        Decimal("0.00"),
    )
    completed_order_count = sum(
        1
        for e in entries
        if e.entry_type in (LedgerEntryType.ORDER_PAYOUT, LedgerEntryType.CUSTOMER_MEAL_SUBSCRIPTION)
        and e.net_amount > Decimal("0.00")
    )
    # Isolate dispute refund reversals from manual admin debit adjustments
    refund_reversals = sum(
        (
            abs(e.net_amount)
            for e in entries
            if e.entry_type == LedgerEntryType.ADJUSTMENT
            and e.net_amount < Decimal("0.00")
            and e.idempotency_key is not None
            and e.idempotency_key.startswith("refund_reversal:")
        ),
        Decimal("0.00"),
    )
    pending_balance = sum((e.net_amount for e in entries if e.payout_status == PayoutStatus.PENDING), Decimal("0.00"))
    settled_total = sum((e.net_amount for e in entries if e.payout_id is not None), Decimal("0.00"))

    return KitchenEarningsSummaryOut(
        kitchen_id=kitchen_id,
        completed_order_count=completed_order_count,
        order_gross_sales=order_gross,
        customer_meal_plan_gross=meal_plan_gross,
        total_commission=commission,
        total_adjustments=adjustments,
        total_refund_reversals=refund_reversals,
        kitchen_platform_fees=platform_fees,
        pending_payable_balance=pending_balance,
        settled_payout_total=settled_total,
        entries=[LedgerEntryOut.model_validate(e) for e in entries],
    )


@router.get("/kitchen/me", response_model=KitchenEarningsSummaryOut)
async def my_kitchen_earnings(
    owner: User = Depends(require_roles(UserRole.KITCHEN)),
    db: AsyncSession = Depends(get_db),
):
    kitchen = (await db.execute(select(Kitchen).where(Kitchen.owner_id == owner.id))).scalar_one_or_none()
    if not kitchen:
        raise HTTPException(status_code=404, detail="Kitchen not found")
    return await _build_summary(db, kitchen.id)


@router.post("/admin/platform-fee", response_model=LedgerEntryOut, status_code=status.HTTP_201_CREATED)
async def charge_kitchen_platform_fee(
    body: PlatformFeeChargeRequest,
    admin: User = Depends(require_roles(UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
):
    """FR-086 & FR-089: Posted as PENDING negative entry so it deducts from the next payout settlement."""
    kitchen = (await db.execute(select(Kitchen).where(Kitchen.id == body.kitchen_id))).scalar_one_or_none()
    if not kitchen:
        raise HTTPException(status_code=404, detail="Kitchen not found")

    entry = KitchenLedgerEntry(
        kitchen_id=kitchen.id,
        entry_type=LedgerEntryType.KITCHEN_PLATFORM_FEE,
        description=body.description,
        gross_amount=body.amount,
        commission_amount=Decimal("0.00"),
        adjustment_amount=Decimal("0.00"),
        net_amount=-body.amount,
        payout_status=PayoutStatus.PENDING,
    )
    db.add(entry)
    await db.flush()
    record_audit(
        db,
        actor=admin,
        action="kitchen.platform_fee_charged",
        target_type="kitchen",
        target_id=str(kitchen.id),
        reason=body.description,
        details={"amount": str(body.amount)},
    )
    await db.commit()
    await db.refresh(entry)
    return entry


@router.post("/admin/settle-payout", status_code=status.HTTP_201_CREATED)
async def settle_kitchen_payout(
    body: SettlePayoutRequest,
    admin: User = Depends(require_roles(UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
):
    """FR-088: Settle all pending credits, adjustments, and platform-fee deductions into an auditable payout."""
    pending = (
        await db.execute(
            select(KitchenLedgerEntry)
            .where(
                KitchenLedgerEntry.kitchen_id == body.kitchen_id,
                KitchenLedgerEntry.payout_status == PayoutStatus.PENDING,
            )
            .with_for_update()
        )
    ).scalars().all()
    if not pending:
        raise HTTPException(status_code=409, detail="No pending ledger entries to settle")

    total = sum((e.net_amount for e in pending), Decimal("0.00"))
    if total <= 0:
        raise HTTPException(
            status_code=409,
            detail=f"Net pending balance (₹{total}) must be positive to settle",
        )

    now = datetime.now(UTC)
    payout = KitchenPayout(
        kitchen_id=body.kitchen_id,
        amount=total,
        provider_reference=body.provider_reference,
        settled_by_id=admin.id,
        settled_at=now,
    )
    db.add(payout)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Payout provider_reference already exists") from exc

    for entry in pending:
        entry.payout_id = payout.id
        entry.payout_status = (
            PayoutStatus.DEDUCTED
            if entry.entry_type == LedgerEntryType.KITCHEN_PLATFORM_FEE
            else PayoutStatus.SETTLED
        )

    record_audit(
        db,
        actor=admin,
        action="kitchen.payout_settled",
        target_type="kitchen_payout",
        target_id=str(payout.id),
        reason=f"Settled {len(pending)} ledger entries",
        details={"amount": str(total), "provider_reference": body.provider_reference},
    )
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Payout provider_reference already exists") from exc

    return {
        "payout_id": str(payout.id),
        "entries_settled": len(pending),
        "amount": str(total),
        "provider_reference": payout.provider_reference,
    }


@router.post("/admin/adjustment", response_model=LedgerEntryOut, status_code=status.HTTP_201_CREATED)
async def post_ledger_adjustment(
    body: LedgerAdjustmentRequest,
    admin: User = Depends(require_roles(UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
):
    """FR-087: Post an audited manual credit (+) or debit (-) ledger adjustment."""
    if body.amount == 0:
        raise HTTPException(status_code=422, detail="Adjustment amount cannot be zero")

    kitchen = (await db.execute(select(Kitchen).where(Kitchen.id == body.kitchen_id))).scalar_one_or_none()
    if not kitchen:
        raise HTTPException(status_code=404, detail="Kitchen not found")

    entry = KitchenLedgerEntry(
        kitchen_id=kitchen.id,
        entry_type=LedgerEntryType.ADJUSTMENT,
        description=body.description,
        gross_amount=Decimal("0.00"),
        commission_amount=Decimal("0.00"),
        adjustment_amount=body.amount,
        net_amount=body.amount,
        payout_status=PayoutStatus.PENDING,
    )
    db.add(entry)
    await db.flush()
    record_audit(
        db,
        actor=admin,
        action="kitchen.ledger_adjusted",
        target_type="kitchen",
        target_id=str(kitchen.id),
        reason=body.description,
        details={"amount": str(body.amount)},
    )
    await db.commit()
    await db.refresh(entry)
    return entry