import uuid
from decimal import Decimal

from sqlalchemy import select

from app.models import Payment, PaymentStatus, Refund, RefundStatus
from tests.conftest import sign_upi_webhook


def _payload(seed_base) -> dict:
    return {
        "kitchen_id": str(seed_base["kitchen"].id),
        "address_id": str(seed_base["address"].id),
        "items": [{"menu_item_id": str(seed_base["menu_item"].id), "quantity": 1}],
    }


async def test_cancel_payment_pending_expires_upi_intent_and_late_webhook_refunds(
    client, seed_base, db_session, fake_arq
):
    cust_h = seed_base["cust_h"]
    order = (await client.post("/orders", headers=cust_h, json=_payload(seed_base))).json()
    ref = (
        await client.post(f"/orders/{order['id']}/payment/select", headers=cust_h, json={"method": "upi"})
    ).json()["provider_reference"]

    cancelled = await client.post(f"/orders/{order['id']}/cancel", headers=cust_h)
    assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"

    db_session.expire_all()
    pay = (
        await db_session.execute(select(Payment).where(Payment.provider_reference == ref))
    ).scalar_one()
    assert pay.status == PaymentStatus.EXPIRED
    assert (await client.get(f"/orders/{order['id']}/refunds", headers=cust_h)).json() == []

    # Money captured after cancellation is still auto-refunded by the late-payment path
    raw, h = sign_upi_webhook({"provider_reference": ref, "status": "succeeded", "amount": order["total_amount"]})
    late = await client.post("/webhooks/upi", content=raw, headers=h)
    assert late.status_code == 200 and late.json()["status"] == "late_payment_refund_initiated"


async def test_customer_cancel_paid_order_creates_linked_capped_refund(client, seed_base, fake_arq):
    cust_h = seed_base["cust_h"]
    order = (await client.post("/orders", headers=cust_h, json=_payload(seed_base))).json()
    ref = (
        await client.post(f"/orders/{order['id']}/payment/select", headers=cust_h, json={"method": "upi"})
    ).json()["provider_reference"]
    raw, h = sign_upi_webhook({"provider_reference": ref, "status": "succeeded", "amount": order["total_amount"]})
    await client.post("/webhooks/upi", content=raw, headers=h)

    assert (await client.post(f"/orders/{order['id']}/cancel", headers=cust_h)).json()["status"] == "cancelled"
    await fake_arq.run_immediate()

    refunds = (await client.get(f"/orders/{order['id']}/refunds", headers=cust_h)).json()
    assert len(refunds) == 1
    assert refunds[0]["payment_id"] is not None
    assert Decimal(refunds[0]["amount"]) == Decimal(order["total_amount"])
    assert refunds[0]["status"] == RefundStatus.COMPLETED.value


async def test_kitchen_reject_paid_order_respects_existing_refund_cap(
    client, seed_base, db_session, fake_arq
):
    cust_h, kit_h = seed_base["cust_h"], seed_base["kit_h"]
    order = (await client.post("/orders", headers=cust_h, json=_payload(seed_base))).json()
    ref = (
        await client.post(f"/orders/{order['id']}/payment/select", headers=cust_h, json={"method": "upi"})
    ).json()["provider_reference"]
    raw, h = sign_upi_webhook({"provider_reference": ref, "status": "succeeded", "amount": order["total_amount"]})
    await client.post("/webhooks/upi", content=raw, headers=h)

    # Simulate an earlier full refund already recorded against this order's payment
    pay = (
        await db_session.execute(select(Payment).where(Payment.provider_reference == ref))
    ).scalar_one()
    db_session.add(
        Refund(
            order_id=uuid.UUID(order["id"]),
            payment_id=pay.id,
            amount=Decimal(order["total_amount"]),
            status=RefundStatus.COMPLETED,
            reason="Pre-existing refund",
        )
    )
    await db_session.commit()

    rej = await client.post(
        f"/orders/{order['id']}/kitchen/reject", headers=kit_h, json={"reason": "Out of stock"}
    )
    assert rej.status_code == 200 and rej.json()["status"] == "rejected"

    db_session.expire_all()
    rows = (
        await db_session.execute(select(Refund).where(Refund.order_id == uuid.UUID(order["id"])))
    ).scalars().all()
    assert len(rows) == 1  # no second refund beyond the cap