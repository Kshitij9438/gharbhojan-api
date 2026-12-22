import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select

from app.core.config import settings
from app.models import KitchenIncident, Order, OrderStatus, Payment, PaymentStatus, Refund, RefundStatus
from app.workers.tasks import expire_unpaid_order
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


async def test_accept_expired_paid_order_creates_capped_refund(client, seed_base, db_session, fake_arq):
    cust_h, kit_h = seed_base["cust_h"], seed_base["kit_h"]
    order = (await client.post("/orders", headers=cust_h, json=_payload(seed_base))).json()
    ref = (
        await client.post(f"/orders/{order['id']}/payment/select", headers=cust_h, json={"method": "upi"})
    ).json()["provider_reference"]
    raw, h = sign_upi_webhook({"provider_reference": ref, "status": "succeeded", "amount": order["total_amount"]})
    await client.post("/webhooks/upi", content=raw, headers=h)

    ord_row = (await db_session.execute(select(Order).where(Order.id == uuid.UUID(order["id"])))).scalar_one()
    ord_row.acceptance_deadline_at = datetime.now(UTC) - timedelta(seconds=5)
    await db_session.commit()

    assert (await client.post(f"/orders/{order['id']}/kitchen/accept", headers=kit_h)).status_code == 409
    await fake_arq.run_immediate()

    refunds = (await client.get(f"/orders/{order['id']}/refunds", headers=cust_h)).json()
    assert len(refunds) == 1
    assert Decimal(refunds[0]["amount"]) == Decimal(order["total_amount"])
    assert refunds[0]["status"] == RefundStatus.COMPLETED.value


async def test_unpaid_order_kitchen_cancel_blocked_and_expire_unpaid_marks_payment_expired(
    client, seed_base, db_session, fake_arq
):
    cust_h, kit_h = seed_base["cust_h"], seed_base["kit_h"]
    order = (await client.post("/orders", headers=cust_h, json=_payload(seed_base))).json()
    ref = (
        await client.post(f"/orders/{order['id']}/payment/select", headers=cust_h, json={"method": "upi"})
    ).json()["provider_reference"]

    # Kitchen cannot cancel an unpaid order it hasn't accepted (and incurs zero penalty)
    r_bad = await client.post(
        f"/orders/{order['id']}/kitchen/cancel", headers=kit_h, json={"reason": "Should not apply"}
    )
    assert r_bad.status_code == 409
    assert (await db_session.execute(select(KitchenIncident))).scalars().all() == []

    # Expiring unpaid order marks both order and its pending payment expired
    ord_row = (await db_session.execute(select(Order).where(Order.id == uuid.UUID(order["id"])))).scalar_one()
    ord_row.payment_deadline_at = datetime.now(UTC) - timedelta(seconds=5)
    await db_session.commit()

    assert await expire_unpaid_order({"redis": fake_arq}, order["id"]) == "expired"
    db_session.expire_all()
    pay = (await db_session.execute(select(Payment).where(Payment.provider_reference == ref))).scalar_one()
    assert pay.status == PaymentStatus.EXPIRED


async def test_dev_confirm_expires_stale_upi_and_commits_expired_window(
    client, seed_base, db_session, fake_arq, monkeypatch
):
    monkeypatch.setattr(settings, "app_env", "development")
    monkeypatch.setattr(settings, "payment_provider", "dev")
    cust_h = seed_base["cust_h"]
    base_payload = _payload(seed_base)

    # 1. Two UPI attempts -> dev-confirm pays latest and expires the older one
    o1 = (await client.post("/orders", headers=cust_h, json=base_payload)).json()
    ref_old = (
        await client.post(f"/orders/{o1['id']}/payment/select", headers=cust_h, json={"method": "upi"})
    ).json()["provider_reference"]
    ref_new = (
        await client.post(f"/orders/{o1['id']}/payment/select", headers=cust_h, json={"method": "upi"})
    ).json()["provider_reference"]

    ok = await client.post(f"/orders/{o1['id']}/payment/dev-confirm", headers=cust_h)
    assert ok.status_code == 200 and ok.json()["status"] == OrderStatus.WAITING_ACCEPTANCE.value

    db_session.expire_all()
    p_old = (await db_session.execute(select(Payment).where(Payment.provider_reference == ref_old))).scalar_one()
    p_new = (await db_session.execute(select(Payment).where(Payment.provider_reference == ref_new))).scalar_one()
    assert p_old.status == PaymentStatus.EXPIRED and p_new.status == PaymentStatus.PAID

    # 2. Expired payment window commits cancellation
    o2 = (await client.post("/orders", headers=cust_h, json=base_payload)).json()
    await client.post(f"/orders/{o2['id']}/payment/select", headers=cust_h, json={"method": "upi"})
    o2_row = (await db_session.execute(select(Order).where(Order.id == uuid.UUID(o2["id"])))).scalar_one()
    o2_row.payment_deadline_at = datetime.now(UTC) - timedelta(seconds=5)
    await db_session.commit()

    assert (await client.post(f"/orders/{o2['id']}/payment/dev-confirm", headers=cust_h)).status_code == 409
    assert (await client.get(f"/orders/{o2['id']}", headers=cust_h)).json()["status"] == OrderStatus.CANCELLED.value


async def test_plan_total_meals_recomputed_doc_prefix_location_bounds_and_ticket_fks(client, seed_base):
    kit_h, cust_h, dp_h = seed_base["kit_h"], seed_base["cust_h"], seed_base["dp_h"]

    # Plan total_meals recomputes when slots change
    plan = (
        await client.post(
            "/subscriptions/plans",
            headers=kit_h,
            json={
                "title": "Slot Resize Plan",
                "plan_type": "daily",
                "slots": ["Lunch"],
                "eligible_days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
                "duration_days": 1,
                "price": "150.00",
                "per_meal_price": "150.00",
            },
        )
    ).json()
    upd = await client.patch(f"/subscriptions/plans/{plan['id']}", headers=kit_h, json={"slots": ["Lunch", "Dinner"]})
    assert upd.status_code == 200 and upd.json()["total_meals"] == 2

    # Cross-user private verification document key blocked on a draft application
    reg = (
        await client.post(
            "/auth/register",
            json={"full_name": "Draft Chef", "phone": "9111199999", "password": "Password123!", "role": "kitchen"},
        )
    ).json()
    draft_kit_h = {"Authorization": f"Bearer {reg['access_token']}"}
    await client.post(
        "/kitchen/application",
        headers=draft_kit_h,
        json={
            "locality_id": str(seed_base["locality"].id),
            "name": "Draft Prefix Kitchen",
            "cuisines": ["North Indian"],
            "address": "10, 5th Cross, Indiranagar",
            "area": "Indiranagar",
            "city": "Bengaluru",
            "latitude": "12.976000",
            "longitude": "77.639000",
            "fssai_number": "DEMO-FSSAI-99998888",
            "fssai_category": "Registration",
        },
    )
    other_id = uuid.uuid4()
    r_doc = await client.post(
        "/kitchen/application/documents",
        headers=draft_kit_h,
        json={"doc_type": "kitchen_photo", "file_key": f"private/verification/{other_id}/leak.jpg"},
    )
    assert r_doc.status_code == 403

    # Out-of-range coordinates rejected (422)
    r_loc = await client.post("/delivery/location", headers=dp_h, params={"current_lat": "120.0", "current_lng": "77.6"})
    assert r_loc.status_code == 422

    # Missing kitchen_id/review_id returns 404 (not FK 500)
    r_tkt = await client.post(
        "/support/tickets",
        headers=cust_h,
        json={
            "category": "report_kitchen",
            "kitchen_id": str(uuid.uuid4()),
            "subject": "Bad kitchen",
            "description": "Missing kitchen reference test",
        },
    )
    assert r_tkt.status_code == 404