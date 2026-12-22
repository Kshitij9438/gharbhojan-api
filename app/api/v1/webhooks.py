from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_audit
from app.core.database import get_db
from app.domain.config import get_or_create_platform_config
from app.domain.notifications import create_notification, enqueue_push_deliveries
from app.integrations import WebhookAuthError, WebhookPayloadError, get_payment_provider
from app.models import (
    CustomerSubscription,
    FulfilmentStatus,
    Kitchen,
    Notification,
    NotificationCategory,
    Order,
    OrderEvent,
    OrderStatus,
    Payment,
    PaymentStatus,
    Refund,
    SubscriptionFulfilment,
    SubscriptionStatus,
)

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


@router.post("/upi")
async def upi_payment_webhook(
    request: Request,
    x_webhook_signature: str | None = Header(default=None, alias="X-Webhook-Signature"),
    x_razorpay_signature: str | None = Header(default=None, alias="X-Razorpay-Signature"),
    db: AsyncSession = Depends(get_db),
):
    signature = x_webhook_signature or x_razorpay_signature
    if not signature:
        raise HTTPException(status_code=401, detail="Missing webhook HMAC signature header")

    raw_body = await request.body()
    try:
        event = get_payment_provider().verify_and_parse_webhook(
            raw_body=raw_body,
            signature_header=signature,
        )
    except WebhookAuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except WebhookPayloadError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    payment = (
        await db.execute(
            select(Payment).where(Payment.provider_reference == event.provider_reference).with_for_update()
        )
    ).scalar_one_or_none()
    if not payment:
        raise HTTPException(status_code=404, detail="Payment reference not found")

    # Idempotency guard (FR-049, NFR-008)
    if payment.status == PaymentStatus.PAID:
        return {"status": "already_processed", "payment_status": payment.status.value}
    if payment.status == PaymentStatus.FAILED and event.status == "failed":
        return {"status": "already_processed", "payment_status": payment.status.value}

    # Verify gateway-reported amount matches expected payment amount
    expected_amt = payment.amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    received_amt = event.amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if received_amt != expected_amt:
        record_audit(
            db,
            actor=None,
            action="payment.amount_mismatch",
            target_type="payment",
            target_id=str(payment.id),
            reason=f"Expected {expected_amt}, received {received_amt}",
            details={"provider_reference": event.provider_reference},
        )
        await db.commit()
        raise HTTPException(status_code=422, detail="Payment amount mismatch")

    now = datetime.now(UTC)
    refund_to_process_id: str | None = None
    notifs: list[Notification] = []

    # --- Branch 1: Order Payment ---
    if payment.order_id is not None:
        order = (
            await db.execute(select(Order).where(Order.id == payment.order_id).with_for_update())
        ).scalar_one()

        if event.status == "succeeded":
            window_expired = bool(
                order.status == OrderStatus.PAYMENT_PENDING
                and order.payment_deadline_at is not None
                and now > order.payment_deadline_at
            )
            if window_expired:
                order.status = OrderStatus.CANCELLED
                order.payment_status = PaymentStatus.EXPIRED
                order.failure_reason = "Auto-cancelled: 5-minute payment window expired"
                db.add(
                    OrderEvent(
                        order_id=order.id,
                        status=OrderStatus.CANCELLED,
                        actor_role="system",
                        note=order.failure_reason,
                    )
                )

            if order.status != OrderStatus.PAYMENT_PENDING:
                payment.status = PaymentStatus.PAID
                payment.verified_at = now
                existing_refund = (
                    await db.execute(select(Refund).where(Refund.payment_id == payment.id))
                ).scalars().first()
                if not existing_refund:
                    refund = Refund(
                        order_id=order.id,
                        payment_id=payment.id,
                        amount=payment.amount,
                        reason=f"Auto-refund: late/conflicting UPI payment received while order was '{order.status.value}'",
                    )
                    db.add(refund)
                    await db.flush()
                    refund_to_process_id = str(refund.id)
                    db.add(
                        OrderEvent(
                            order_id=order.id,
                            status=order.status,
                            actor_role="payment_gateway",
                            note=f"Late/conflicting UPI payment ({payment.provider_reference}) auto-queued for full refund",
                        )
                    )
                await db.commit()
                if refund_to_process_id:
                    await request.app.state.arq.enqueue_job("process_refund", refund_to_process_id)
                return {
                    "status": "late_payment_refund_initiated",
                    "order_status": order.status.value,
                    "refund_id": refund_to_process_id,
                }

            payment.status = PaymentStatus.PAID
            payment.verified_at = now
            order.payment_status = PaymentStatus.PAID
            order.payment_deadline_at = None
            kitchen = (await db.execute(select(Kitchen).where(Kitchen.id == order.kitchen_id))).scalar_one()
            cfg = await get_or_create_platform_config(db)
            enqueue_kitchen_timeout = False

            if order.accepted_at is None:
                order.status = OrderStatus.WAITING_ACCEPTANCE
                order.acceptance_deadline_at = now + timedelta(seconds=cfg.kitchen_accept_seconds)
                enqueue_kitchen_timeout = True
                db.add(
                    OrderEvent(
                        order_id=order.id,
                        status=OrderStatus.WAITING_ACCEPTANCE,
                        actor_role="payment_gateway",
                        note=(
                            f"UPI payment verified (ref: {payment.provider_reference}); "
                            f"kitchen notified ({cfg.kitchen_accept_seconds}s window)"
                        ),
                    )
                )
                notifs.append(
                    await create_notification(
                        db,
                        user_id=order.customer_id,
                        category=NotificationCategory.PAYMENT,
                        title=f"Payment confirmed for {order.order_code}",
                        body=f"UPI payment of ₹{payment.amount} verified. Sent to kitchen for acceptance.",
                        entity_type="order",
                        entity_id=str(order.id),
                        is_transactional=True,
                    )
                )
                notifs.append(
                    await create_notification(
                        db,
                        user_id=kitchen.owner_id,
                        category=NotificationCategory.ORDER,
                        title=f"New paid order {order.order_code}",
                        body=f"UPI payment verified. Accept within {cfg.kitchen_accept_seconds}s.",
                        entity_type="order",
                        entity_id=str(order.id),
                        is_transactional=True,
                    )
                )
            else:
                order.status = OrderStatus.PAYMENT_CONFIRMED
                db.add(
                    OrderEvent(
                        order_id=order.id,
                        status=OrderStatus.PAYMENT_CONFIRMED,
                        actor_role="payment_gateway",
                        note=f"UPI payment verified (ref: {payment.provider_reference})",
                    )
                )
                notifs.append(
                    await create_notification(
                        db,
                        user_id=order.customer_id,
                        category=NotificationCategory.PAYMENT,
                        title=f"Payment confirmed for {order.order_code}",
                        body=f"UPI payment of ₹{payment.amount} verified. Kitchen can now begin preparation.",
                        entity_type="order",
                        entity_id=str(order.id),
                        is_transactional=True,
                    )
                )
                notifs.append(
                    await create_notification(
                        db,
                        user_id=kitchen.owner_id,
                        category=NotificationCategory.PAYMENT,
                        title=f"Payment verified for {order.order_code}",
                        body="UPI payment confirmed. You may begin preparing the meal.",
                        entity_type="order",
                        entity_id=str(order.id),
                        is_transactional=True,
                    )
                )
        else:
            enqueue_kitchen_timeout = False
            payment.status = PaymentStatus.FAILED
            if order.status == OrderStatus.PAYMENT_PENDING:
                other_pending = (
                    await db.execute(
                        select(Payment.id).where(
                            Payment.order_id == order.id,
                            Payment.status == PaymentStatus.PENDING,
                            Payment.id != payment.id,
                        )
                    )
                ).scalars().first()
                if other_pending is None:
                    order.payment_status = PaymentStatus.FAILED
            db.add(
                OrderEvent(
                    order_id=order.id,
                    status=order.status,
                    actor_role="payment_gateway",
                    note=f"UPI payment failed (ref: {payment.provider_reference})",
                )
            )
            notifs.append(
                await create_notification(
                    db,
                    user_id=order.customer_id,
                    category=NotificationCategory.PAYMENT,
                    title=f"UPI payment failed for {order.order_code}",
                    body="Please retry payment or select COD before your payment window expires.",
                    entity_type="order",
                    entity_id=str(order.id),
                    is_transactional=True,
                )
            )

        await db.commit()
        if enqueue_kitchen_timeout:
            await request.app.state.arq.enqueue_job(
                "expire_unaccepted_order",
                str(order.id),
                _defer_by=timedelta(seconds=cfg.kitchen_accept_seconds),
            )
        await enqueue_push_deliveries(request.app.state.arq, notifs)
        return {
            "status": "processed",
            "order_status": order.status.value,
            "payment_status": payment.status.value,
        }

    # --- Branch 2: Subscription Full-Plan Payment ---
    if payment.subscription_id is not None:
        sub = (
            await db.execute(
                select(CustomerSubscription)
                .where(CustomerSubscription.id == payment.subscription_id)
                .with_for_update()
            )
        ).scalar_one()

        if event.status == "succeeded":
            sub_window_expired = bool(
                sub.status == SubscriptionStatus.PENDING_PAYMENT
                and sub.payment_deadline_at is not None
                and now > sub.payment_deadline_at
            )
            if sub_window_expired:
                sub.status = SubscriptionStatus.EXPIRED
                fulfilments = (
                    await db.execute(
                        select(SubscriptionFulfilment).where(SubscriptionFulfilment.subscription_id == sub.id)
                    )
                ).scalars().all()
                for f in fulfilments:
                    if f.status == FulfilmentStatus.SCHEDULED:
                        f.status = FulfilmentStatus.CANCELLED

            if sub.status != SubscriptionStatus.PENDING_PAYMENT:
                payment.status = PaymentStatus.PAID
                payment.verified_at = now
                existing_refund = (
                    await db.execute(select(Refund).where(Refund.payment_id == payment.id))
                ).scalars().first()
                if not existing_refund:
                    refund = Refund(
                        subscription_id=sub.id,
                        payment_id=payment.id,
                        amount=payment.amount,
                        reason=f"Auto-refund: late UPI payment for subscription in state '{sub.status.value}'",
                    )
                    db.add(refund)
                    await db.flush()
                    refund_to_process_id = str(refund.id)
                await db.commit()
                if refund_to_process_id:
                    await request.app.state.arq.enqueue_job("process_refund", refund_to_process_id)
                return {
                    "status": "late_subscription_payment_refund_initiated",
                    "subscription_status": sub.status.value,
                    "refund_id": refund_to_process_id,
                }

            # FR-085: Activate subscription WITHOUT upfront unearned kitchen credit;
            # kitchen earns 1/N per meal upon delivery.
            payment.status = PaymentStatus.PAID
            payment.verified_at = now
            sub.status = SubscriptionStatus.ACTIVE
            notifs.append(
                await create_notification(
                    db,
                    user_id=sub.customer_id,
                    category=NotificationCategory.SUBSCRIPTION,
                    title=f"Subscription active: {sub.plan_title_snapshot}",
                    body=f"Payment of ₹{payment.amount} verified. Meals begin on {sub.start_date.isoformat()}.",
                    entity_type="subscription",
                    entity_id=str(sub.id),
                    is_transactional=True,
                )
            )
        else:
            payment.status = PaymentStatus.FAILED
            notifs.append(
                await create_notification(
                    db,
                    user_id=sub.customer_id,
                    category=NotificationCategory.SUBSCRIPTION,
                    title=f"Subscription payment failed: {sub.plan_title_snapshot}",
                    body="Your UPI payment failed. Please retry before your payment window expires.",
                    entity_type="subscription",
                    entity_id=str(sub.id),
                    is_transactional=True,
                )
            )

        await db.commit()
        await enqueue_push_deliveries(request.app.state.arq, notifs)
        return {
            "status": "processed",
            "subscription_status": sub.status.value,
            "payment_status": payment.status.value,
        }

    # --- Branch 3: Per-Meal Subscription Fulfilment Payment (FR-053) ---
    if payment.fulfilment_id is not None:
        # Consistent lock order: CustomerSubscription -> SubscriptionFulfilment
        sub_id = (
            await db.execute(
                select(SubscriptionFulfilment.subscription_id).where(
                    SubscriptionFulfilment.id == payment.fulfilment_id
                )
            )
        ).scalar_one()
        sub = (
            await db.execute(
                select(CustomerSubscription)
                .where(CustomerSubscription.id == sub_id)
                .with_for_update()
            )
        ).scalar_one()
        fulfilment = (
            await db.execute(
                select(SubscriptionFulfilment)
                .where(SubscriptionFulfilment.id == payment.fulfilment_id)
                .with_for_update()
            )
        ).scalar_one()

        if event.status == "succeeded":
            meal_window_expired = bool(
                fulfilment.payment_status == PaymentStatus.PENDING
                and fulfilment.payment_deadline_at is not None
                and now > fulfilment.payment_deadline_at
            )
            if meal_window_expired:
                fulfilment.payment_status = PaymentStatus.EXPIRED

            if (
                sub.status != SubscriptionStatus.ACTIVE
                or fulfilment.status != FulfilmentStatus.SCHEDULED
                or fulfilment.payment_status != PaymentStatus.PENDING
            ):
                payment.status = PaymentStatus.PAID
                payment.verified_at = now
                existing_refund = (
                    await db.execute(select(Refund).where(Refund.payment_id == payment.id))
                ).scalars().first()
                if not existing_refund:
                    refund = Refund(
                        fulfilment_id=fulfilment.id,
                        payment_id=payment.id,
                        amount=payment.amount,
                        reason=f"Auto-refund: late/conflicting UPI payment for meal in state '{fulfilment.status.value}'",
                    )
                    db.add(refund)
                    await db.flush()
                    refund_to_process_id = str(refund.id)
                await db.commit()
                if refund_to_process_id:
                    await request.app.state.arq.enqueue_job("process_refund", refund_to_process_id)
                return {
                    "status": "late_fulfilment_payment_refund_initiated",
                    "fulfilment_status": fulfilment.status.value,
                    "refund_id": refund_to_process_id,
                }

            payment.status = PaymentStatus.PAID
            payment.verified_at = now
            fulfilment.payment_status = PaymentStatus.PAID
            fulfilment.payment_deadline_at = None
            notifs.append(
                await create_notification(
                    db,
                    user_id=sub.customer_id,
                    category=NotificationCategory.PAYMENT,
                    title=f"Meal payment confirmed ({fulfilment.meal_slot})",
                    body=f"UPI payment of ₹{payment.amount} verified for {fulfilment.scheduled_date.isoformat()}.",
                    entity_type="subscription_fulfilment",
                    entity_id=str(fulfilment.id),
                    is_transactional=True,
                )
            )
        else:
            payment.status = PaymentStatus.FAILED
            if fulfilment.payment_status == PaymentStatus.PENDING:
                fulfilment.payment_status = PaymentStatus.FAILED
            notifs.append(
                await create_notification(
                    db,
                    user_id=sub.customer_id,
                    category=NotificationCategory.PAYMENT,
                    title=f"Meal payment failed ({fulfilment.meal_slot})",
                    body=f"UPI payment for {fulfilment.scheduled_date.isoformat()} failed. Please retry or select COD.",
                    entity_type="subscription_fulfilment",
                    entity_id=str(fulfilment.id),
                    is_transactional=True,
                )
            )

        await db.commit()
        await enqueue_push_deliveries(request.app.state.arq, notifs)
        return {
            "status": "processed",
            "fulfilment_status": fulfilment.status.value,
            "payment_status": payment.status.value,
        }

    raise HTTPException(status_code=500, detail="Payment record has no linked target")