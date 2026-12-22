import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select

from app.domain.geo import ist_today
from app.models import KitchenIncident, Order, OrderStatus
from app.workers.tasks import expire_unaccepted_order, expire_unpaid_order
from tests.conftest import sign_upi_webhook


async def test_order_lifecycle_payment_gate_hmac_and_privacy(client, seed_base, fake_arq):
    cust_h, kit_h = seed_base["cust_h"], seed_base["kit_h"]
    kitchen_id = str(seed_base["kitchen"].id)
    addr_id = str(seed_base["address"].id)
    item_id = str(seed_base["menu_item"].id)

    # FR-066: Pre-acceptance customer cancel allowed
    r = await client.post(
        "/orders",
        headers=cust_h,
        json={"kitchen_id": kitchen_id, "address_id": addr_id, "items": [{"menu_item_id": item_id, "quantity": 1}]},
    )
    assert r.status_code == 201
    c_id = r.json()["id"]
    assert (await client.post(f"/orders/{c_id}/cancel", headers=cust_h)).json()["status"] == "cancelled"

    # Place main order -> payment_pending
    r = await client.post(
        "/orders",
        headers=cust_h,
        json={"kitchen_id": kitchen_id, "address_id": addr_id, "items": [{"menu_item_id": item_id, "quantity": 1}]},
    )
    assert r.status_code == 201
    order = r.json()
    order_id = order["id"]
    assert "line1" in order["delivery_address_snapshot"]

    # Payment-first flow: order starts in payment_pending; kitchen cannot see it or get notified until paid
    assert order["status"] == "payment_pending"
    assert (await client.get(f"/orders/{order_id}", headers=kit_h)).status_code == 404
    assert order_id not in [o["id"] for o in (await client.get("/orders", headers=kit_h)).json()]
    assert (await client.get("/notifications", headers=kit_h)).json() == []
    assert (await client.post(f"/orders/{order_id}/kitchen/accept", headers=kit_h)).status_code == 409
    assert (await client.post(f"/orders/{order_id}/kitchen/prepare", headers=kit_h)).status_code == 409

    # FR-095: First-order COD blocked
    cod_r = await client.post(f"/orders/{order_id}/payment/select", headers=cust_h, json={"method": "cod"})
    assert cod_r.status_code == 400 and cod_r.json()["code"] == "COD_NEW_CUSTOMER_BLOCKED"

    # UPI intent created (still payment_pending, kitchen still not notified)
    upi_r = await client.post(f"/orders/{order_id}/payment/select", headers=cust_h, json={"method": "upi"})
    ref = upi_r.json()["provider_reference"]
    assert upi_r.json()["order"]["status"] == "payment_pending"
    assert (await client.get("/notifications", headers=kit_h)).json() == []

    # Bug 6: Bad HMAC rejected (401); wrong amount rejected (422)
    raw, bad_h = sign_upi_webhook({"provider_reference": ref, "status": "succeeded", "amount": order["total_amount"]}, secret="wrong-secret-value")
    assert (await client.post("/webhooks/upi", content=raw, headers=bad_h)).status_code == 401

    raw_amt, amt_h = sign_upi_webhook({"provider_reference": ref, "status": "succeeded", "amount": "1.00"})
    assert (await client.post("/webhooks/upi", content=raw_amt, headers=amt_h)).status_code == 422

    # Valid webhook confirms payment -> waiting_acceptance & notifies kitchen; duplicate is idempotent
    raw_ok, ok_h = sign_upi_webhook({"provider_reference": ref, "status": "succeeded", "amount": order["total_amount"]})
    wh1 = await client.post("/webhooks/upi", content=raw_ok, headers=ok_h)
    assert wh1.status_code == 200 and wh1.json()["order_status"] == "waiting_acceptance"

    # INT-004 (Bug 7): Kitchen can now view the paid order, with customer doorstep fields redacted
    kit_view = (await client.get(f"/orders/{order_id}", headers=kit_h)).json()
    snap = kit_view["delivery_address_snapshot"]
    assert set(snap.keys()) == {"area", "city", "pincode"}

    wh2 = await client.post("/webhooks/upi", content=raw_ok, headers=ok_h)
    assert wh2.status_code == 200 and wh2.json()["status"] == "already_processed"
    kit_notifs = (await client.get("/notifications", headers=kit_h)).json()
    assert any(n["entity_id"] == order_id for n in kit_notifs)
    assert order_id in [o["id"] for o in (await client.get("/orders", headers=kit_h)).json()]

    # Kitchen accepts paid order -> payment_confirmed; post-accept customer cancel blocked (409)
    assert (await client.post(f"/orders/{order_id}/kitchen/accept", headers=kit_h)).json()["status"] == "payment_confirmed"
    assert (await client.post(f"/orders/{order_id}/cancel", headers=cust_h)).status_code == 409

    # Prep -> Ready (delivery notified only after ready)
    assert (await client.post(f"/orders/{order_id}/kitchen/prepare", headers=kit_h)).json()["status"] == "preparing"
    assert (await client.post(f"/orders/{order_id}/kitchen/ready", headers=kit_h)).json()["status"] == "ready_for_pickup"

    # Drain push notification jobs
    assert await fake_arq.run_immediate()


async def test_late_conflicting_upi_auto_refunds_and_completes(client, seed_base, db_session, fake_arq):
    cust_h, kit_h, dp_h = seed_base["cust_h"], seed_base["kit_h"], seed_base["dp_h"]
    kitchen_id = str(seed_base["kitchen"].id)
    addr_id = str(seed_base["address"].id)
    item_id = str(seed_base["menu_item"].id)

    # Deliver 1st UPI order to unlock COD
    o1 = (
        await client.post(
            "/orders",
            headers=cust_h,
            json={"kitchen_id": kitchen_id, "address_id": addr_id, "items": [{"menu_item_id": item_id, "quantity": 1}]},
        )
    ).json()
    ref1 = (await client.post(f"/orders/{o1['id']}/payment/select", headers=cust_h, json={"method": "upi"})).json()["provider_reference"]
    raw, h = sign_upi_webhook({"provider_reference": ref1, "status": "succeeded", "amount": o1["total_amount"]})
    await client.post("/webhooks/upi", content=raw, headers=h)
    await client.post(f"/orders/{o1['id']}/kitchen/accept", headers=kit_h)
    await client.post(f"/orders/{o1['id']}/kitchen/prepare", headers=kit_h)
    await client.post(f"/orders/{o1['id']}/kitchen/ready", headers=kit_h)
    offer = (await client.get("/delivery/offers", headers=dp_h)).json()[0]
    await client.post(f"/delivery/offers/{offer['id']}/accept", headers=dp_h)
    await client.post(f"/delivery/orders/{o1['id']}/pickup", headers=dp_h)
    await client.post(f"/delivery/orders/{o1['id']}/complete", headers=dp_h)

    # 2nd order: start UPI, then switch to COD, then late UPI webhook arrives
    o2 = (
        await client.post(
            "/orders",
            headers=cust_h,
            json={"kitchen_id": kitchen_id, "address_id": addr_id, "items": [{"menu_item_id": item_id, "quantity": 1}]},
        )
    ).json()
    upi_ref = (await client.post(f"/orders/{o2['id']}/payment/select", headers=cust_h, json={"method": "upi"})).json()["provider_reference"]
    cod_r = await client.post(f"/orders/{o2['id']}/payment/select", headers=cust_h, json={"method": "cod"})
    assert cod_r.status_code == 200 and cod_r.json()["order"]["status"] == "waiting_acceptance"

    raw_late, h_late = sign_upi_webhook({"provider_reference": upi_ref, "status": "succeeded", "amount": o2["total_amount"]})
    late_r = await client.post("/webhooks/upi", content=raw_late, headers=h_late)
    assert late_r.status_code == 200 and late_r.json()["status"] == "late_payment_refund_initiated"

    # Run process_refund + customer refund notification via fake_arq
    await fake_arq.run_immediate()
    refunds = (await client.get(f"/orders/{o2['id']}/refunds", headers=cust_h)).json()
    assert len(refunds) == 1
    assert refunds[0]["status"] == "completed"
    assert Decimal(refunds[0]["amount"]) == Decimal(o2["total_amount"])
    assert refunds[0]["provider_refund_ref"].startswith("RFND_DEV_")


async def test_ist_service_date_capacity_and_timeout_workers(client, seed_base, db_session, fake_arq):
    cust_h, kit_h = seed_base["cust_h"], seed_base["kit_h"]
    kitchen_id = str(seed_base["kitchen"].id)
    addr_id = str(seed_base["address"].id)
    item_id = str(seed_base["menu_item"].id)

    # Set daily_capacity = 1
    await client.patch("/kitchen/ops", headers=kit_h, json={"daily_capacity": 1})

    tomorrow = (ist_today() + timedelta(days=1)).isoformat()
    day_after = (ist_today() + timedelta(days=2)).isoformat()

    # Pre-order for today rejected
    r_bad = await client.post(
        "/orders",
        headers=cust_h,
        json={
            "kitchen_id": kitchen_id,
            "address_id": addr_id,
            "order_type": "preorder",
            "scheduled_slot": "Lunch",
            "scheduled_date": ist_today().isoformat(),
            "items": [{"menu_item_id": item_id, "quantity": 1}],
        },
    )
    assert r_bad.status_code == 422

    # 1st pre-order for tomorrow succeeds, 2nd blocked, day-after succeeds
    r1 = await client.post(
        "/orders",
        headers=cust_h,
        json={
            "kitchen_id": kitchen_id,
            "address_id": addr_id,
            "order_type": "preorder",
            "scheduled_slot": "Lunch",
            "scheduled_date": tomorrow,
            "items": [{"menu_item_id": item_id, "quantity": 1}],
        },
    )
    assert r1.status_code == 201 and r1.json()["service_date"] == tomorrow
    order1_id = r1.json()["id"]

    r2 = await client.post(
        "/orders",
        headers=cust_h,
        json={
            "kitchen_id": kitchen_id,
            "address_id": addr_id,
            "order_type": "preorder",
            "scheduled_slot": "Dinner",
            "scheduled_date": tomorrow,
            "items": [{"menu_item_id": item_id, "quantity": 1}],
        },
    )
    assert r2.status_code == 400

    r3 = await client.post(
        "/orders",
        headers=cust_h,
        json={
            "kitchen_id": kitchen_id,
            "address_id": addr_id,
            "order_type": "preorder",
            "scheduled_slot": "Lunch",
            "scheduled_date": day_after,
            "items": [{"menu_item_id": item_id, "quantity": 1}],
        },
    )
    assert r3.status_code == 201
    order3_id = r3.json()["id"]

    # Pay order1 so it moves to waiting_acceptance, then force acceptance deadline in past
    ref1 = (await client.post(f"/orders/{order1_id}/payment/select", headers=cust_h, json={"method": "upi"})).json()["provider_reference"]
    raw1, h1 = sign_upi_webhook({"provider_reference": ref1, "status": "succeeded", "amount": r1.json()["total_amount"]})
    await client.post("/webhooks/upi", content=raw1, headers=h1)
    ord1 = (await db_session.execute(select(Order).where(Order.id == uuid.UUID(order1_id)))).scalar_one()
    ord1.acceptance_deadline_at = datetime.now(UTC) - timedelta(seconds=5)
    await db_session.commit()

    assert await expire_unaccepted_order({"redis": fake_arq}, order1_id) == "rejected"
    await fake_arq.run_immediate()
    r1_refunds = (await client.get(f"/orders/{order1_id}/refunds", headers=cust_h)).json()
    assert len(r1_refunds) == 1 and r1_refunds[0]["status"] == "completed"
    incidents = (await db_session.execute(select(KitchenIncident))).scalars().all()
    assert len(incidents) == 1 and incidents[0].incident_type.value == "acceptance_timeout"

    # order3 starts in payment_pending -> force payment deadline in past -> worker auto-cancels
    ord3 = (await db_session.execute(select(Order).where(Order.id == uuid.UUID(order3_id)))).scalar_one()
    ord3.payment_deadline_at = datetime.now(UTC) - timedelta(seconds=5)
    await db_session.commit()

    assert await expire_unpaid_order({"redis": fake_arq}, order3_id) == "expired"
    updated3 = (await client.get(f"/orders/{order3_id}", headers=cust_h)).json()
    assert updated3["status"] == OrderStatus.CANCELLED.value