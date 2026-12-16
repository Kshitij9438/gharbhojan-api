from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import secrets

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.domain.geo import haversine_km
from app.domain.ledger import credit_subscription_meal_earned
from app.domain.notifications import create_notification
from app.models import (
    CustomerSubscription,
    FulfilmentStatus,
    Kitchen,
    Notification,
    NotificationCategory,
    Order,
    OrderEvent,
    OrderItem,
    OrderStatus,
    OrderType,
    Payment,
    PaymentMethod,
    PaymentStatus,
    PlatformConfig,
    Refund,
    RefundStatus,
    SubscriptionFulfilment,
    SubscriptionPaymentOption,
    SubscriptionStatus,
    User,
)

TERMINAL_FULFILMENT_STATUSES = {
    FulfilmentStatus.DELIVERED,
    FulfilmentStatus.SKIPPED,
    FulfilmentStatus.CANCELLED,
    FulfilmentStatus.MISSED,
}


async def remaining_refundable_amount(db: AsyncSession, payment: Payment) -> Decimal:
    """Cap cumulative partial refunds at the original captured Payment.amount."""
    already_refunded = (
        await db.execute(
            select(func.coalesce(func.sum(Refund.amount), 0)).where(
                Refund.payment_id == payment.id,
                Refund.status != RefundStatus.FAILED,
            )
        )
    ).scalar_one()
    remaining = (payment.amount - Decimal(str(already_refunded))).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    return max(remaining, Decimal("0.00"))


def maybe_complete_subscription(sub: CustomerSubscription) -> bool:
    """Mark an ACTIVE subscription COMPLETED once every scheduled fulfilment reaches a terminal state."""
    if sub.status != SubscriptionStatus.ACTIVE or not sub.fulfilments:
        return False
    if all(f.status in TERMINAL_FULFILMENT_STATUSES for f in sub.fulfilments):
        sub.status = SubscriptionStatus.COMPLETED
        return True
    return False


async def materialize_fulfilment_order(
    db: AsyncSession,
    *,
    fulfilment: SubscriptionFulfilment,
    sub: CustomerSubscription,
    kitchen: Kitchen,
    cfg: PlatformConfig,
    actor: User | None,
) -> tuple[Order, list[Notification]]:
    """Create a real Order linked to a paid SubscriptionFulfilment (shared by manual & auto-dispatch)."""
    if sub.payment_option == SubscriptionPaymentOption.PER_MEAL:
        order_payment_method = fulfilment.payment_method
        order_payment_status = fulfilment.payment_status
    else:
        order_payment_method = PaymentMethod.UPI
        order_payment_status = PaymentStatus.PAID

    now = datetime.now(timezone.utc)
    snap = dict(sub.address_snapshot)
    lat_val = snap.get("lat")
    lng_val = snap.get("lng")
    if lat_val is not None and lng_val is not None:
        dist = haversine_km(float(lat_val), float(lng_val), float(kitchen.latitude), float(kitchen.longitude))
    else:
        dist = 1.0
    dist_dec = Decimal(str(dist)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    if cfg.subscription_auto_confirm:
        initial_order_status = OrderStatus.PAYMENT_CONFIRMED
        accepted_at = now
        event_note = "Subscription meal auto-confirmed and unlocked for preparation (OQ-004)"
    else:
        initial_order_status = OrderStatus.WAITING_ACCEPTANCE
        accepted_at = None
        event_note = f"Subscription meal awaiting kitchen acceptance ({cfg.kitchen_accept_seconds}s window)"

    order = Order(
        order_code=f"SUB-{secrets.token_hex(3).upper()}",
        customer_id=sub.customer_id,
        kitchen_id=kitchen.id,
        order_type=OrderType.SCHEDULED,
        scheduled_slot=fulfilment.meal_slot,
        service_date=fulfilment.scheduled_date,
        delivery_address_snapshot=snap,
        kitchen_name_snapshot=kitchen.name,
        distance_km=dist_dec,
        subtotal=sub.per_meal_price_snapshot,
        delivery_fee=Decimal("0.00"),
        commission_rate_snapshot=cfg.commission_rate,
        total_amount=sub.per_meal_price_snapshot,
        status=initial_order_status,
        payment_method=order_payment_method,
        payment_status=order_payment_status,
        acceptance_deadline_at=now + timedelta(seconds=cfg.kitchen_accept_seconds),
        accepted_at=accepted_at,
        prep_estimate_mins=20,
        items=[
            OrderItem(
                item_name=f"{sub.plan_title_snapshot} ({fulfilment.meal_slot})",
                unit_price=sub.per_meal_price_snapshot,
                quantity=1,
                is_veg=sub.is_veg_snapshot,
            )
        ],
        events=[
            OrderEvent(
                status=initial_order_status,
                actor_id=actor.id if actor else None,
                actor_role=actor.role.value if actor else "system",
                note=event_note,
            )
        ],
    )
    db.add(order)
    await db.flush()
    fulfilment.order_id = order.id

    notifs: list[Notification] = [
        await create_notification(
            db,
            user_id=sub.customer_id,
            category=NotificationCategory.SUBSCRIPTION,
            title=f"Today's {fulfilment.meal_slot} meal is scheduled ({order.order_code})",
            body=f"{kitchen.name} has received your {sub.plan_title_snapshot} meal for {fulfilment.scheduled_date.isoformat()}.",
            entity_type="order",
            entity_id=str(order.id),
            is_transactional=True,
        ),
        await create_notification(
            db,
            user_id=kitchen.owner_id,
            category=NotificationCategory.SUBSCRIPTION,
            title=f"Subscription meal ready to prepare ({order.order_code})",
            body=(
                f"{sub.plan_title_snapshot} ({fulfilment.meal_slot})"
                + ("" if cfg.subscription_auto_confirm else f" — accept within {cfg.kitchen_accept_seconds}s.")
            ),
            entity_type="order",
            entity_id=str(order.id),
            is_transactional=True,
        ),
    ]
    return order, notifs


async def reconcile_failed_subscription_order(
    db: AsyncSession,
    *,
    order: Order,
    target_status: FulfilmentStatus,
    reason: str,
    issue_refund: bool = True,
) -> tuple[bool, str | None]:
    """
    Shared reconciliation hook for any failed order linked to a SubscriptionFulfilment.
    Under earned-on-delivery accounting:
    - If issue_refund=True: refund the customer's meal share; kitchen was never credited so no clawback is needed.
    - If issue_refund=False (e.g. customer-fault undeliverable or staff no-refund force-cancel):
      no customer refund is issued and kitchen earns the prepared meal credit (for prepaid UPI/FULL_PLAN).
    Strict lock order: CustomerSubscription -> SubscriptionFulfilment.
    """
    link = (
        await db.execute(
            select(SubscriptionFulfilment.id, SubscriptionFulfilment.subscription_id).where(
                SubscriptionFulfilment.order_id == order.id
            )
        )
    ).first()
    if not link:
        return False, None

    fulfilment_id, subscription_id = link

    sub = (
        await db.execute(
            select(CustomerSubscription)
            .where(CustomerSubscription.id == subscription_id)
            .options(selectinload(CustomerSubscription.fulfilments))
            .with_for_update()
        )
    ).scalar_one()

    fulfilment = (
        await db.execute(
            select(SubscriptionFulfilment)
            .where(SubscriptionFulfilment.id == fulfilment_id)
            .with_for_update()
        )
    ).scalar_one()

    if fulfilment.status != FulfilmentStatus.SCHEDULED:
        return True, None

    fulfilment.status = target_status
    refund_id: str | None = None

    if sub.payment_option == SubscriptionPaymentOption.PER_MEAL:
        pending_pays = (
            await db.execute(
                select(Payment).where(
                    Payment.fulfilment_id == fulfilment.id,
                    Payment.status == PaymentStatus.PENDING,
                )
            )
        ).scalars().all()
        for p in pending_pays:
            p.status = PaymentStatus.EXPIRED

        paid_pay = (
            await db.execute(
                select(Payment).where(
                    Payment.fulfilment_id == fulfilment.id,
                    Payment.status == PaymentStatus.PAID,
                    Payment.method == PaymentMethod.UPI,
                )
            )
        ).scalars().first()

        if issue_refund and paid_pay:
            refundable = await remaining_refundable_amount(db, paid_pay)
            amt = min(paid_pay.amount, refundable)
            if amt > Decimal("0.00"):
                refund = Refund(
                    fulfilment_id=fulfilment.id,
                    payment_id=paid_pay.id,
                    amount=amt,
                    reason=reason,
                )
                db.add(refund)
                await db.flush()
                refund_id = str(refund.id)
        elif not issue_refund and paid_pay:
            await credit_subscription_meal_earned(
                db,
                sub=sub,
                fulfilment=fulfilment,
                order=order,
                reason_prefix="No-refund closed subscription meal",
            )
            db.add(
                OrderEvent(
                    order_id=order.id,
                    status=order.status,
                    actor_role="system",
                    note="Subscription meal closed without refund; kitchen credited per no-refund policy",
                )
            )
    else:
        if issue_refund:
            paid_sub_pay = (
                await db.execute(
                    select(Payment).where(
                        Payment.subscription_id == sub.id,
                        Payment.status == PaymentStatus.PAID,
                    )
                )
            ).scalars().first()
            total_meals = len(sub.fulfilments)
            if paid_sub_pay and total_meals > 0:
                ratio = Decimal("1") / Decimal(total_meals)
                raw_amt = (sub.price_snapshot * ratio).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                refundable = await remaining_refundable_amount(db, paid_sub_pay)
                amt = min(raw_amt, refundable)
                if amt > Decimal("0.00"):
                    refund = Refund(
                        fulfilment_id=fulfilment.id,
                        payment_id=paid_sub_pay.id,
                        amount=amt,
                        reason=reason,
                    )
                    db.add(refund)
                    await db.flush()
                    refund_id = str(refund.id)
        else:
            await credit_subscription_meal_earned(
                db,
                sub=sub,
                fulfilment=fulfilment,
                order=order,
                reason_prefix="No-refund closed subscription meal",
            )
            db.add(
                OrderEvent(
                    order_id=order.id,
                    status=order.status,
                    actor_role="system",
                    note="Subscription meal closed without refund; kitchen credited per no-refund policy",
                )
            )

    for f in sub.fulfilments:
        if f.id == fulfilment.id:
            f.status = target_status
    maybe_complete_subscription(sub)

    return True, refund_id