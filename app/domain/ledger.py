import uuid
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    CustomerSubscription,
    KitchenLedgerEntry,
    LedgerEntryType,
    Order,
    PayoutStatus,
    Refund,
    SubscriptionFulfilment,
    SubscriptionPaymentOption,
)


async def _find_by_key(db: AsyncSession, key: str) -> KitchenLedgerEntry | None:
    return (
        await db.execute(
            select(KitchenLedgerEntry).where(KitchenLedgerEntry.idempotency_key == key)
        )
    ).scalar_one_or_none()


async def credit_order_delivery(
    db: AsyncSession,
    *,
    order: Order,
    reason_prefix: str = "Completed order",
) -> KitchenLedgerEntry:
    """FR-085: Idempotently post kitchen earning when a regular order is delivered or closed without refund."""
    key = f"order_delivery:{order.id}"
    existing = await _find_by_key(db, key)
    if existing is not None:
        return existing

    commission = (order.subtotal * order.commission_rate_snapshot).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    net_earning = (order.subtotal - commission).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    entry = KitchenLedgerEntry(
        kitchen_id=order.kitchen_id,
        order_id=order.id,
        entry_type=LedgerEntryType.ORDER_PAYOUT,
        description=f"{reason_prefix} {order.order_code}",
        gross_amount=order.subtotal,
        commission_amount=commission,
        adjustment_amount=Decimal("0.00"),
        net_amount=net_earning,
        payout_status=PayoutStatus.PENDING,
        idempotency_key=key,
    )
    db.add(entry)
    return entry


async def credit_subscription_meal_earned(
    db: AsyncSession,
    *,
    sub: CustomerSubscription,
    fulfilment: SubscriptionFulfilment,
    order: Order,
    reason_prefix: str = "Subscription delivery",
) -> KitchenLedgerEntry | None:
    """
    FR-085: Credit kitchen ONLY when a subscription meal is earned (delivered or closed
    without customer refund). Caps cumulative FULL_PLAN credits at sub.price_snapshot.
    """
    key = f"fulfilment_earned:{fulfilment.id}"
    existing = await _find_by_key(db, key)
    if existing is not None:
        return existing

    if sub.payment_option == SubscriptionPaymentOption.FULL_PLAN:
        total_meals = len(sub.fulfilments)
        if total_meals <= 0:
            return None
        already_credited_gross = (
            await db.execute(
                select(func.coalesce(func.sum(KitchenLedgerEntry.gross_amount), 0)).where(
                    KitchenLedgerEntry.subscription_id == sub.id,
                    KitchenLedgerEntry.entry_type == LedgerEntryType.CUSTOMER_MEAL_SUBSCRIPTION,
                )
            )
        ).scalar_one()
        remaining_gross = max(
            (sub.price_snapshot - Decimal(str(already_credited_gross))).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            ),
            Decimal("0.00"),
        )
        raw_meal_gross = (sub.price_snapshot / Decimal(total_meals)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        meal_gross = min(raw_meal_gross, remaining_gross)
    else:
        meal_gross = order.subtotal

    if meal_gross <= Decimal("0.00"):
        return None

    commission = (meal_gross * order.commission_rate_snapshot).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    net_earning = (meal_gross - commission).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    entry = KitchenLedgerEntry(
        kitchen_id=order.kitchen_id,
        order_id=order.id,
        subscription_id=sub.id,
        entry_type=LedgerEntryType.CUSTOMER_MEAL_SUBSCRIPTION,
        description=(
            f"{reason_prefix} — {sub.plan_title_snapshot} "
            f"({fulfilment.scheduled_date.isoformat()} {fulfilment.meal_slot})"
        ),
        gross_amount=meal_gross,
        commission_amount=commission,
        adjustment_amount=Decimal("0.00"),
        net_amount=net_earning,
        payout_status=PayoutStatus.PENDING,
        idempotency_key=key,
    )
    db.add(entry)
    return entry


async def post_dispute_refund_reversal(
    db: AsyncSession,
    *,
    order: Order,
    refund: Refund,
    subscription_id: uuid.UUID | None = None,
    basis_amount: Decimal | None = None,
) -> KitchenLedgerEntry | None:
    """Optionally debit kitchen ledger for an already-credited order/meal refunded in a support dispute."""
    key = f"refund_reversal:{refund.id}"
    existing = await _find_by_key(db, key)
    if existing is not None:
        return existing

    earned_entries = (
        await db.execute(
            select(KitchenLedgerEntry).where(
                KitchenLedgerEntry.order_id == order.id,
                KitchenLedgerEntry.entry_type.in_(
                    [LedgerEntryType.ORDER_PAYOUT, LedgerEntryType.CUSTOMER_MEAL_SUBSCRIPTION]
                ),
            )
        )
    ).scalars().all()
    if not earned_entries:
        return None

    total_earned_net = sum((e.net_amount for e in earned_entries), Decimal("0.00"))
    total_earned_comm = sum((e.commission_amount for e in earned_entries), Decimal("0.00"))
    prior_debits = (
        await db.execute(
            select(func.coalesce(func.sum(KitchenLedgerEntry.net_amount), 0)).where(
                KitchenLedgerEntry.order_id == order.id,
                KitchenLedgerEntry.entry_type == LedgerEntryType.ADJUSTMENT,
            )
        )
    ).scalar_one()

    remaining_net = max(
        (total_earned_net + Decimal(str(prior_debits))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
        Decimal("0.00"),
    )
    denom = basis_amount if (basis_amount is not None and basis_amount > Decimal("0.00")) else order.total_amount
    if remaining_net <= Decimal("0.00") or denom <= Decimal("0.00"):
        return None

    ratio = min(Decimal("1"), refund.amount / denom)
    rev_net = -min(
        (total_earned_net * ratio).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
        remaining_net,
    )
    rev_comm = -(total_earned_comm * ratio).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if rev_net == Decimal("0.00"):
        return None

    entry = KitchenLedgerEntry(
        kitchen_id=order.kitchen_id,
        order_id=order.id,
        subscription_id=subscription_id,
        entry_type=LedgerEntryType.ADJUSTMENT,
        description=f"Dispute refund debit for {order.order_code}: {refund.reason}",
        gross_amount=Decimal("0.00"),
        commission_amount=rev_comm,
        adjustment_amount=rev_net,
        net_amount=rev_net,
        payout_status=PayoutStatus.PENDING,
        idempotency_key=key,
    )
    db.add(entry)
    return entry