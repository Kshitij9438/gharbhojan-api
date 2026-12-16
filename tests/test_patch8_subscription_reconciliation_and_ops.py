from datetime import datetime, time, timedelta
from decimal import Decimal
import uuid

from sqlalchemy import select

from app.domain.geo import IST, ist_today
from app.models import DeliveryAssignment, Kitchen, OrderStatus, SubscriptionStatus
from app.workers.tasks import auto_dispatch_due_fulfilments
from tests.conftest import sign_upi_webhook


async def test_failed_subscription_order_reconciles_refunds_and_reverses_ledger(client, seed_base, fake_arq):
    """Bugs 1 & 2: Cancelled/undeliverable subscription order reconciles fulfilment, refunds linked payment & reverses ledger."""
    cust_h, kit_h, dp_h, sup_h = (
        seed_base["cust_h"],
        seed_base["kit_h"],
        seed_base["dp_h"],
        seed_base["support_h"],
    )
    addr_id = str(seed_base["address"].id)

    # 20-day FULL_PLAN (₹2000 -> ₹100/meal; upfront net credit = ₹1760 -> ₹88/meal)
    plan = (
        await client.post(
            "/subscriptions/plans",
            headers=kit_h,
            json={
                "title": "Reconcile Monthly Lunch",
                "plan_type": "monthly",
                "slots": ["Lunch"],
                "eligible_days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
                "duration_days": 20,
                "price": "2000.00",
                "per_meal_price": "100.00",
            },
        )
    ).json()
    sub = (
        await client.post(
            "/subscriptions",
            headers=cust_h,
            json={
                "plan_id": plan["id"],
                "address_id": addr_id,
                "payment_option": "full_plan",
                "start_date": ist_today().isoformat(),
            },
        )
    ).json()
    raw, h = sign_upi_webhook({"provider_reference": sub["payment_reference"], "status": "succeeded", "amount": "2000.00"})
    await client.post("/webhooks/upi", content=raw, headers=h)

    # Kitchen lists today's fulfilments with redacted area and sees can_dispatch=True
    kit_list = (await client.get("/subscriptions/kitchen/fulfilments", headers=kit_h)).json()
    assert len(kit_list) == 1
    assert kit_list[0]["can_dispatch"] is True
    assert kit_list[0]["delivery_area"] == "Indiranagar"
    assert "line1" not in kit_list[0]

    # Dispatch today's meal -> kitchen cancels post-acceptance
    disp = await client.post(f"/subscriptions/fulfilments/{kit_list[0]['fulfilment_id']}/dispatch", headers=kit_h)
    assert disp.status_code == 201
    order_id = disp.json()["id"]

    can = await client.post(f"/orders/{order_id}/kitchen/cancel", headers=kit_h, json={"reason": "Burner broke"})
    assert can.status_code == 200
    await fake_arq.run_immediate()

    # Fulfilment moved to CANCELLED (not stuck SCHEDULED), pro-rata ₹100 refunded with non-null payment_id, ledger reversed by ₹88!
    mine = (await client.get("/subscriptions/mine", headers=cust_h)).json()[0]
    assert mine["fulfilments"][0]["status"] == "cancelled"

    refunds = (await client.get(f"/orders/{order_id}/refunds", headers=cust_h)).json()
    assert len(refunds) == 1
    assert refunds[0]["status"] == "completed"
    assert refunds[0]["payment_id"] is not None
    assert Decimal(refunds[0]["amount"]) == Decimal("100.00")

    ledger = (await client.get("/ledger/kitchen/me", headers=kit_h)).json()
    assert Decimal(ledger["pending_payable_balance"]) == Decimal("1672.00")  # 1760 - 88


async def test_manual_acceptance_subscription_mode_and_auto_dispatch_cron(client, seed_base, fake_arq):
    """subscription_auto_confirm=False accepts directly to PAYMENT_CONFIRMED; auto-dispatch cron works in slot window."""
    adm_h, cust_h, kit_h, dp_h = (
        seed_base["admin_h"],
        seed_base["cust_h"],
        seed_base["kit_h"],
        seed_base["dp_h"],
    )
    await client.patch(
        "/admin/config",
        headers=adm_h,
        json={"subscription_auto_confirm": False, "reason": "Test manual acceptance OQ-004"},
    )

    plan = (
        await client.post(
            "/subscriptions/plans",
            headers=kit_h,
            json={
                "title": "Auto-Dispatch Daily Plan",
                "plan_type": "daily",
                "slots": ["Lunch"],
                "eligible_days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
                "duration_days": 1,
                "price": "150.00",
                "per_meal_price": "150.00",
            },
        )
    ).json()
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
    raw, h = sign_upi_webhook({"provider_reference": sub["payment_reference"], "status": "succeeded", "amount": "150.00"})
    await client.post("/webhooks/upi", content=raw, headers=h)

    # Cron runs during the Lunch lead window (11:45 AM IST) -> auto-dispatches into WAITING_ACCEPTANCE
    lunch_dispatch_time = datetime.combine(ist_today(), time(11, 45), tzinfo=IST)
    dispatched = await auto_dispatch_due_fulfilments({"redis": fake_arq}, now_ist=lunch_dispatch_time)
    assert dispatched == 1

    mine = (await client.get("/subscriptions/mine", headers=cust_h)).json()[0]
    order_id = mine["fulfilments"][0]["order_id"]
    assert order_id is not None

    ord_before = (await client.get(f"/orders/{order_id}", headers=kit_h)).json()
    assert ord_before["status"] == OrderStatus.WAITING_ACCEPTANCE.value

    # Kitchen accepts -> straight to PAYMENT_CONFIRMED (NO payment_pending, NO payment_deadline_at)
    acc = (await client.post(f"/orders/{order_id}/kitchen/accept", headers=kit_h)).json()
    assert acc["status"] == OrderStatus.PAYMENT_CONFIRMED.value
    assert acc["payment_deadline_at"] is None

    # Complete delivery -> single-meal subscription auto-transitions to COMPLETED
    await client.post(f"/orders/{order_id}/kitchen/prepare", headers=kit_h)
    await client.post(f"/orders/{order_id}/kitchen/ready", headers=kit_h)
    offer = (await client.get("/delivery/offers", headers=dp_h)).json()[0]
    await client.post(f"/delivery/offers/{offer['id']}/accept", headers=dp_h)
    await client.post(f"/delivery/orders/{order_id}/pickup", headers=dp_h)
    await client.post(f"/delivery/orders/{order_id}/complete", headers=dp_h)

    mine_done = (await client.get("/subscriptions/mine", headers=cust_h)).json()[0]
    assert mine_done["status"] == SubscriptionStatus.COMPLETED.value
    assert mine_done["served_meals"] == 1


async def test_operating_hours_validation_fail_closed_and_assignment_history_preserved(
    client, seed_base, db_session, fake_arq
):
    """Bad hours/empty days rejected; suspended partner assignment kept in DB."""
    adm_h, cust_h, kit_h, dp_h = (
        seed_base["admin_h"],
        seed_base["cust_h"],
        seed_base["kit_h"],
        seed_base["dp_h"],
    )

    # Invalid operating_hours or empty operating_days rejected (422)
    assert (await client.patch("/kitchen/ops", headers=kit_h, json={"operating_hours": "whenever"})).status_code == 422
    assert (await client.patch("/kitchen/ops", headers=kit_h, json={"operating_days": []})).status_code == 422

    # Slot time outside operating hours rejected for pre-order
    await client.patch("/kitchen/ops", headers=kit_h, json={"operating_hours": "09:00 AM - 08:00 PM"})
    tomorrow = (ist_today() + timedelta(days=1)).isoformat()
    r_late_slot = await client.post(
        "/orders",
        headers=cust_h,
        json={
            "kitchen_id": str(seed_base["kitchen"].id),
            "address_id": str(seed_base["address"].id),
            "order_type": "preorder",
            "scheduled_slot": "Dinner 10:30 PM",
            "scheduled_date": tomorrow,
            "items": [{"menu_item_id": str(seed_base["menu_item"].id), "quantity": 1}],
        },
    )
    assert r_late_slot.status_code == 400 and "outside kitchen operating hours" in r_late_slot.text

    # Restore 24h window and test partner suspension BEFORE pickup preserves assignment history & allows reassignment
    await client.patch("/kitchen/ops", headers=kit_h, json={"operating_hours": "12:00 AM - 11:59 PM"})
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
    await client.post(f"/orders/{o['id']}/kitchen/accept", headers=kit_h)
    ref = (await client.post(f"/orders/{o['id']}/payment/select", headers=cust_h, json={"method": "upi"})).json()["provider_reference"]
    raw, h = sign_upi_webhook({"provider_reference": ref, "status": "succeeded", "amount": o["total_amount"]})
    await client.post("/webhooks/upi", content=raw, headers=h)
    await client.post(f"/orders/{o['id']}/kitchen/prepare", headers=kit_h)
    await client.post(f"/orders/{o['id']}/kitchen/ready", headers=kit_h)
    offer = (await client.get("/delivery/offers", headers=dp_h)).json()[0]
    await client.post(f"/delivery/offers/{offer['id']}/accept", headers=dp_h)

    # Suspend partner BEFORE pickup -> order goes back to READY_FOR_PICKUP and failed assignment row is preserved!
    await client.patch(
        f"/admin/users/{seed_base['partner'].id}/status",
        headers=adm_h,
        json={"status": "suspended", "reason": "Pre-pickup suspension"},
    )
    assert (await client.get(f"/orders/{o['id']}", headers=adm_h)).json()["status"] == OrderStatus.READY_FOR_PICKUP.value

    # Provision a 2nd partner, bring online -> accepts & completes; both assignment rows exist in DB
    p2 = (
        await client.post(
            "/admin/users",
            headers=adm_h,
            json={
                "role": "delivery",
                "full_name": "Second Rider",
                "phone": "9777788888",
                "password": "Password123!",
                "vehicle_type": "Bike",
                "vehicle_number": "KA-01-BB-1111",
            },
        )
    ).json()
    p2_tok = (await client.post("/auth/login", json={"phone": "9777788888", "password": "Password123!"})).json()["access_token"]
    p2_h = {"Authorization": f"Bearer {p2_tok}"}
    await client.patch("/delivery/availability", headers=p2_h, json={"is_online": True})

    offer2 = (await client.get("/delivery/offers", headers=p2_h)).json()[0]
    assert (await client.post(f"/delivery/offers/{offer2['id']}/accept", headers=p2_h)).status_code == 200

    all_assignments = (
        await db_session.execute(select(DeliveryAssignment).where(DeliveryAssignment.order_id == uuid.UUID(o["id"])))
    ).scalars().all()
    assert len(all_assignments) == 2
    assert sum(1 for a in all_assignments if a.failed_at is not None) == 1
    assert sum(1 for a in all_assignments if a.failed_at is None) == 1