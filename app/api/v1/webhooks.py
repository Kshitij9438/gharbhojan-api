from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.models import Order, OrderEvent, OrderStatus, Payment, PaymentStatus
from app.schemas.slice2 import UpiWebhookPayload

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


@router.post("/upi")
async def upi_payment_webhook(
    body: UpiWebhookPayload,
    x_webhook_secret: str = Header(..., alias="X-Webhook-Secret"),
    db: AsyncSession = Depends(get_db),
):
    if x_webhook_secret != settings.upi_webhook_secret:
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

    payment = (
        await db.execute(
            select(Payment).where(Payment.provider_reference == body.provider_reference).with_for_update()
        )
    ).scalar_one_or_none()
    if not payment:
        raise HTTPException(status_code=404, detail="Payment reference not found")

    # Idempotency guard (FR-049, NFR-008): repeated delivery is a safe no-op
    if payment.status in (PaymentStatus.PAID, PaymentStatus.FAILED):
        return {"status": "already_processed", "payment_status": payment.status.value}

    order = (
        await db.execute(select(Order).where(Order.id == payment.order_id).with_for_update())
    ).scalar_one()

    now = datetime.now(timezone.utc)
    if body.status == "succeeded":
        if order.status != OrderStatus.PAYMENT_PENDING:
            # Late webhook after order already expired/cancelled — record for refund/reconciliation
            payment.status = PaymentStatus.PAID
            payment.verified_at = now
            await db.commit()
            return {"status": "late_payment_flagged", "order_status": order.status.value}

        payment.status = PaymentStatus.PAID
        payment.verified_at = now
        order.payment_status = PaymentStatus.PAID
        order.status = OrderStatus.PAYMENT_CONFIRMED
        db.add(
            OrderEvent(
                order_id=order.id,
                status=OrderStatus.PAYMENT_CONFIRMED,
                actor_role="payment_gateway",
                note=f"UPI payment verified (ref: {payment.provider_reference})",
            )
        )
    else:
        payment.status = PaymentStatus.FAILED
        order.payment_status = PaymentStatus.FAILED
        db.add(
            OrderEvent(
                order_id=order.id,
                status=order.status,
                actor_role="payment_gateway",
                note=f"UPI payment failed (ref: {payment.provider_reference})",
            )
        )

    await db.commit()
    return {"status": "processed", "order_status": order.status.value, "payment_status": payment.status.value}