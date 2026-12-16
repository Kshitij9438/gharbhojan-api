from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

from sqlalchemy import select

from app.domain.geo import WEEKDAY_NAMES, ist_today
from app.domain.notifications import create_notification
from app.models import (
    DeliveryOffer,
    Kitchen,
    Notification,
    NotificationCategory,
    NotificationDeliveryStatus,
    Refund,
    RefundStatus,
)
from app.workers.tasks import expire_delivery_offer, sweep_overdue_timers
from tests.conftest import sign_upi_webhook


async def test_owner_cannot_spoof_fssai_date_and_suspended_kitchen_cannot_accept(client, seed_base, db_session):
    """Bugs 1 & 6: Approval overwrites FSSAI from verified doc; suspended kitchen cannot accept pending orders."""
    adm_h, cust_h, kit_h = seed_base["admin_h"], seed_base["cust_h"], seed_base["kit_h"]
    locality_id = str(seed_base["locality"].id)

    # Register kitchen owner attempting to inject fssai_valid_until = 2099-01-01
    reg = (
        await client.post(
            "/auth/register",
            json={"full_name": "Sneaky Chef", "phone": "9811122233", "password": "Password123!", "role": "kitchen"},
        )
    ).json()
    sneaky_h = {"Authorization": f"Bearer {reg['access_token']}"}

    # Coordinates outside locality radius (Whitefield under Indiranagar) must fail (400)
    r_far = await client.post(
        "/kitchen/application",
        headers=sneaky_h,
        json={
            "locality_id": locality_id,
            "name": "Too Far Kitchen",
            "cuisines": ["North Indian"],
            "address": "Whitefield Main Rd",
            "area": "Whitefield",
            "city": "Bengaluru",
            "latitude": "12.969800",
            "longitude": "77.750000",
            "fssai_number": "DEMO-FAR-001",
            "fssai_category": "Registration",
        },
    )
    assert r_far.status_code == 400 and "outside" in r_far.text

    draft = (
        await client.post(
            "/kitchen/application",
            headers=sneaky_h,
            json={
                "locality_id": locality_id,
                "name": "Sneaky Date Kitchen",
                "cuisines": ["North Indian"],
                "address": "12, 6th Cross, Indiranagar",
                "area": "Indiranagar",
                "city": "Bengaluru",
                "latitude": "12.976000",
                "longitude": "77.639000",
                "fssai_number": "DEMO-SNEAKY-001",
                "fssai_category": "Registration",
                "fssai_valid_until": "2099-01-01",
            },
        )
    ).json()

    real_expiry = (ist_today() + timedelta(days=45)).isoformat()
    doc_ids = []
    for dt in ("identity_proof", "address_proof", "fssai_licence", "kitchen_photo"):
        payload = {"doc_type": dt, "file_key": f"docs/{dt}.jpg"}
        if dt == "fssai_licence":
            payload["valid_until"] = real_expiry
        doc = (await client.post("/kitchen/application/documents", headers=sneaky_h, json=payload)).json()
        doc_ids.append(doc["id"])
    await client.post("/kitchen/application/submit", headers=sneaky_h)
    for did in doc_ids:
        rev = await client.post(
            f"/admin/documents/{did}/review",
            headers=adm_h,
            json={"status": "verified", "reason": "Verified OK"},
        )
        assert rev.status_code == 200

    assert (
        await client.post(
            f"/admin/kitchen-applications/{draft['id']}/decision",
            headers=adm_h,
            json={"status": "approved", "reason": "Verified"},
        )
    ).status_code == 200

    # Kitchen's authoritative fssai_valid_until MUST equal the verified doc date, NOT 2099-01-01
    k_row = (await db_session.execute(select(Kitchen).where(Kitchen.id == uuid.UUID(draft["kitchen_id"])))).scalar_one()
    assert k_row.fssai_valid_until.isoformat() == real_expiry

    # Bug 6: Place order -> suspend kitchen -> kitchen CANNOT accept the pending order (403)
    o = (
        await client.post(
            "/orders",
            headers=cust_h,
            json={
                "kitchen_id": str(seed_base["kitchen"].id),
                "address_id": str(seed_base["address"].id),
                "items": [{"menu_item_id": str(seed_base["menu_item"].id), "quantity": 1}],
            },
        )
    ).json()
    await client.post(
        f"/admin/kitchens/{seed_base['kitchen'].id}/suspend?is_active=false&reason=Hygiene+check",
        headers=adm_h,
    )
    assert (await client.post(f"/orders/{o['id']}/kitchen/accept", headers=kit_h)).status_code == 403


async def test_buy_plan_deliver_one_settle_then_cancel_leaves_zero_clawback(client, seed_base, fake_arq):
    """Bug 2 & Bug 7: Earned-on-delivery prevents unearned payout; is_veg=False respected on subscription order."""
    adm_h, cust_h, kit_h, dp_h = (
        seed_base["admin_h"],
        seed_base["cust_h"],
        seed_base["kit_h"],
        seed_base["dp_h"],
    )

    plan = (
        await client.post(
            "/subscriptions/plans",
            headers=kit_h,
            json={
                "title": "Non-Veg Monthly Lunch",
                "plan_type": "monthly",
                "slots": ["Lunch"],
                "eligible_days": list(WEEKDAY_NAMES),
                "duration_days": 20,
                "price": "2000.00",
                "per_meal_price": "100.00",
                "is_veg": False,
            },
        )
    ).json()
    assert plan["is_veg"] is False

    sub = (
        await client.post(
            "/subscriptions",
            headers=cust_h,
            json={
                "plan_id": plan["id"],
                "address_id": str(seed_base["address"].id),
                "payment_option": "full_plan",
                "start_date": ist_today().isoformat(),
            },
        )
    ).json()
    raw, h = sign_upi_webhook({"provider_reference": sub["payment_reference"], "status": "succeeded", "amount": "2000.00"})
    await client.post("/webhooks/upi", content=raw, headers=h)

    # Zero payable right after purchase (no unearned payout possible!)
    ledger0 = (await client.get("/ledger/kitchen/me", headers=kit_h)).json()
    assert Decimal(ledger0["pending_payable_balance"]) == Decimal("0.00")

    # Deliver meal #1 -> verify is_veg=False on OrderItem, kitchen earns ₹88, admin settles ₹88
    disp = (await client.post(f"/subscriptions/fulfilments/{sub['fulfilments'][0]['id']}/dispatch", headers=kit_h)).json()
    assert disp["items"][0]["is_veg"] is False

    order_id = disp["id"]
    await client.post(f"/orders/{order_id}/kitchen/prepare", headers=kit_h)
    await client.post(f"/orders/{order_id}/kitchen/ready", headers=kit_h)
    offer = (await client.get("/delivery/offers", headers=dp_h)).json()[0]
    await client.post(f"/delivery/offers/{offer['id']}/accept", headers=dp_h)
    await client.post(f"/delivery/orders/{order_id}/pickup", headers=dp_h)
    await client.post(f"/delivery/orders/{order_id}/complete", headers=dp_h)

    settle = await client.post(
        "/ledger/admin/settle-payout",
        headers=adm_h,
        json={"kitchen_id": str(seed_base["kitchen"].id), "provider_reference": "PAYOUT_SUB_001"},
    )
    assert settle.status_code == 201 and Decimal(settle.json()["amount"]) == Decimal("88.00")

    # Customer cancels remaining 19 meals -> refunded ₹1900; kitchen pending balance stays ₹0.00 (never negative!)
    can = await client.post(f"/subscriptions/{sub['id']}/cancel", headers=cust_h)
    assert can.status_code == 200 and can.json()["refund_initiated"] is True
    await fake_arq.run_immediate()

    refunds = (await client.get(f"/subscriptions/{sub['id']}/refunds", headers=cust_h)).json()
    assert Decimal(refunds[0]["amount"]) == Decimal("1900.00")

    ledger_after = (await client.get("/ledger/kitchen/me", headers=kit_h)).json()
    assert Decimal(ledger_after["pending_payable_balance"]) == Decimal("0.00")
    assert Decimal(ledger_after["settled_payout_total"]) == Decimal("88.00")
    assert ledger_after["completed_order_count"] == 1


async def test_rider_privacy_retried_offer_view_outbox_sweep_quote_dispute_and_null_patch(
    client, seed_base, db_session, fake_arq
):
    """Bugs 3, 4, 5 + quote, address CRUD, dispute refund, and null-PATCH guard."""
    cust_h, kit_h, dp_h, sup_h = (
        seed_base["cust_h"],
        seed_base["kit_h"],
        seed_base["dp_h"],
        seed_base["support_h"],
    )
    kitchen_id = str(seed_base["kitchen"].id)
    addr_id = str(seed_base["address"].id)
    item_id = str(seed_base["menu_item"].id)

    # Smaller issue: sending explicit null on non-nullable PATCH fields returns 422 (not 500)
    assert (await client.patch("/auth/me", headers=cust_h, json={"full_name": None})).status_code == 422
    assert (await client.patch("/kitchen/profile", headers=kit_h, json={"name": None})).status_code == 422
    assert (await client.patch(f"/kitchen/menu/{item_id}", headers=kit_h, json={"price": None})).status_code == 422

    # FR-005: Address update & delete
    a2 = (
        await client.post(
            "/auth/addresses",
            headers=cust_h,
            json={"label": "Work", "line1": "100 Ft Rd", "area": "Indiranagar", "city": "Bengaluru", "pincode": "560038"},
        )
    ).json()
    a2_upd = await client.patch(f"/auth/addresses/{a2['id']}", headers=cust_h, json={"label": "Office"})
    assert a2_upd.status_code == 200 and a2_upd.json()["label"] == "Office"
    assert (await client.delete(f"/auth/addresses/{a2['id']}", headers=cust_h)).status_code == 204

    # FR-030 & FR-033: Checkout quote returns exact fees + COD eligibility before order submission
    quote = await client.post(
        "/orders/quote",
        headers=cust_h,
        json={"kitchen_id": kitchen_id, "address_id": addr_id, "items": [{"menu_item_id": item_id, "quantity": 1}]},
    )
    assert quote.status_code == 200
    q = quote.json()
    assert Decimal(q["subtotal"]) == Decimal("165.00")
    assert Decimal(q["delivery_fee"]) > Decimal("0.00")
    assert q["cod_eligible"] is False and "First order" in q["cod_ineligible_reason"]

    # Place order -> pay -> ready -> expire offer #1 -> retry offer #2 to SAME partner
    o = (
        await client.post(
            "/orders",
            headers=cust_h,
            json={"kitchen_id": kitchen_id, "address_id": addr_id, "items": [{"menu_item_id": item_id, "quantity": 1}]},
        )
    ).json()
    await client.post(f"/orders/{o['id']}/kitchen/accept", headers=kit_h)
    ref = (await client.post(f"/orders/{o['id']}/payment/select", headers=cust_h, json={"method": "upi"})).json()["provider_reference"]
    raw, h = sign_upi_webhook({"provider_reference": ref, "status": "succeeded", "amount": o["total_amount"]})
    await client.post("/webhooks/upi", content=raw, headers=h)
    await client.post(f"/orders/{o['id']}/kitchen/prepare", headers=kit_h)
    await client.post(f"/orders/{o['id']}/kitchen/ready", headers=kit_h)

    offer1 = (await client.get("/delivery/offers", headers=dp_h)).json()[0]
    o1_row = (await db_session.execute(select(DeliveryOffer).where(DeliveryOffer.id == uuid.UUID(offer1["id"])))).scalar_one()
    o1_row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    await db_session.commit()
    await expire_delivery_offer({"redis": fake_arq}, offer1["id"])

    # Bug 5: Partner now has 2 DeliveryOffer rows for this order -> GET /orders/{id} MUST return 200 (not 500)
    r_retried_view = await client.get(f"/orders/{o['id']}", headers=dp_h)
    assert r_retried_view.status_code == 200 and "line1" not in r_retried_view.json()["delivery_address_snapshot"]

    # Accept offer #2 -> full address visible while active -> deliver -> address REDACTED again (Bug 4 / INT-004)
    offer2 = (await client.get("/delivery/offers", headers=dp_h)).json()[0]
    await client.post(f"/delivery/offers/{offer2['id']}/accept", headers=dp_h)
    assert "line1" in (await client.get(f"/orders/{o['id']}", headers=dp_h)).json()["delivery_address_snapshot"]

    await client.post(f"/delivery/orders/{o['id']}/pickup", headers=dp_h)
    await client.post(f"/delivery/orders/{o['id']}/complete", headers=dp_h)

    post_deliv_view = (await client.get(f"/orders/{o['id']}", headers=dp_h)).json()
    assert "line1" not in post_deliv_view["delivery_address_snapshot"]

    # FR-071: Post-delivery Support dispute refund with kitchen debit -> simulate Redis drop -> outbox sweep recovers!
    disp_r = await client.post(
        f"/operations/orders/{o['id']}/dispute-refund",
        headers=sup_h,
        json={"amount": "50.00", "reason": "Cold food reported with photo proof", "debit_kitchen": True},
    )
    assert disp_r.status_code == 200 and disp_r.json()["ledger_debited"] is True
    refund_id = disp_r.json()["refund_id"]

    # Clear fake_arq to simulate Redis outage between commit and enqueue, then backdate created_at
    fake_arq.jobs.clear()
    r_row = (await db_session.execute(select(Refund).where(Refund.id == uuid.UUID(refund_id)))).scalar_one()
    r_row.created_at = datetime.now(timezone.utc) - timedelta(seconds=30)

    n_row = await create_notification(
        db_session,
        user_id=seed_base["customer"].id,
        category=NotificationCategory.SYSTEM,
        title="Outbox recovery test",
        body="Testing stuck push sweep",
        is_transactional=True,
    )
    n_row.created_at = datetime.now(timezone.utc) - timedelta(seconds=30)
    notif_id = n_row.id
    await db_session.commit()

    # Bug 3: Outbox sweep recovers both the orphaned refund and orphaned push notification!
    swept = await sweep_overdue_timers({"redis": fake_arq})
    assert swept["stuck_refunds_processed"] == 1
    assert swept["stuck_pushes_processed"] >= 1

    db_session.expire_all()
    assert (await db_session.execute(select(Refund).where(Refund.id == uuid.UUID(refund_id)))).scalar_one().status == RefundStatus.COMPLETED
    assert (await db_session.execute(select(Notification).where(Notification.id == notif_id))).scalar_one().delivery_status == NotificationDeliveryStatus.SENT