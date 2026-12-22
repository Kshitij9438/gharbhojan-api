import uuid
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.subscriptions import (
    remaining_refundable_amount,
    remaining_target_refundable_amount,
)
from app.models import Order, Payment, PaymentMethod, PaymentStatus, Refund


async def expire_pending_payments(db: AsyncSession, *, order_id: uuid.UUID) -> int:
    """Mark any still-pending payment intents for an order as expired (caller commits)."""
    pending = (
        await db.execute(
            select(Payment).where(Payment.order_id == order_id, Payment.status == PaymentStatus.PENDING)
        )
    ).scalars().all()
    for p in pending:
        p.status = PaymentStatus.EXPIRED
    return len(pending)


async def create_capped_order_refund(
    db: AsyncSession,
    *,
    order: Order,
    reason: str,
) -> str | None:
    """
    Create a refund for a paid UPI one-time order, capped by BOTH the payment-level and the
    per-order remaining refundable amount. Returns the refund id, or None when nothing is refundable
    (no paid UPI payment on the order, or already fully refunded). Caller commits and enqueues process_refund.
    """
    paid_payment = (
        await db.execute(
            select(Payment)
            .where(
                Payment.order_id == order.id,
                Payment.status == PaymentStatus.PAID,
                Payment.method == PaymentMethod.UPI,
            )
            .order_by(Payment.created_at.desc())
        )
    ).scalars().first()
    if paid_payment is None:
        return None

    pay_rem = await remaining_refundable_amount(db, paid_payment)
    target_rem = await remaining_target_refundable_amount(db, max_amount=order.total_amount, order_id=order.id)
    amt = min(order.total_amount, pay_rem, target_rem)
    if amt <= Decimal("0.00"):
        return None

    refund = Refund(
        order_id=order.id,
        payment_id=paid_payment.id,
        amount=amt,
        reason=reason,
    )
    db.add(refund)
    await db.flush()
    return str(refund.id)