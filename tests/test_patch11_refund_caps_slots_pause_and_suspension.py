import uuid
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal

from alembic.config import Config
from sqlalchemy import select, text

from alembic import command
from app.domain.geo import IST, WEEKDAY_NAMES, ist_today
from app.models import (
    AuditLog,
    CustomerSubscription,
    DocumentType,
    DocumentVerificationStatus,
    FulfilmentStatus,
    Kitchen,
    KitchenApplication,
    KitchenLedgerEntry,
    LedgerEntryType,
    OrderStatus,
    PayoutStatus,
    RefundStatus,
    SubscriptionFulfilment,
    SubscriptionStatus,
    VerificationDocument,
)
from app.workers.tasks import auto_dispatch_due_fulfilments, sweep_overdue_timers
from tests.conftest import sign_upi_webhook, test_engine


async def _place_and_pay_order(client, seed_base) -> dict:
    cust_h, kit_h = seed_base["cust_h"], seed_base["kit_h"]
    order = (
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
    await client.post(f"/orders/{order['id']}/kitchen/accept", headers=kit_h)
    ref = (
        await client.post(f"/orders/{order['id']}/payment/select", headers=cust_h, json={"method": "upi"})
    ).json()["provider_reference"]
    raw, h = sign_upi_webhook({"provider_reference": ref, "status": "succeeded", "amount": order["total_amount"]})
    await client.post("/webhooks/upi", content=raw, headers=h)
    return order


async def test_undeliverable_double_refund_blocked_full_plan_pool_cap_and_reversal_metrics(
    client, seed_base, fake_arq
):
    """Bug 1 + smaller ledger fixes: attribution required before dispute refund, per-meal cap, 1/N reversal basis, reversal metric isolation."""
    adm_h, cust_h, kit_h, dp_h, sup_h = (
        seed_base["admin_h"],
        seed_base["cust_h"],
        seed_base["kit_h"],
        seed_base["dp_h"],
        seed_base["support_h"],
    )

    # 1. Undeliverable order: dispute-refund MUST be blocked (409) until fault attribution is recorded
    o = await _place_and_pay_order(client, seed_base)
    await client.post(f"/orders/{o['id']}/kitchen/prepare", headers=kit_h)
    await client.post(f"/orders/{o['id']}/kitchen/ready", headers=kit_h)
    offer = (await client.get("/delivery/offers", headers=dp_h)).json()[0]
    await client.post(f"/delivery/offers/{offer['id']}/accept", headers=dp_h)
    await client.post(f"/delivery/orders/{o['id']}/pickup", headers=dp_h)
    await client.post(f"/delivery/orders/{o['id']}/undeliverable", headers=dp_h, json={"reason": "Box damaged"})

    r_pre_attr = await client.post(
        f"/operations/orders/{o['id']}/dispute-refund",
        headers=sup_h,
        json={"reason": "Premature refund before attribution"},
    )
    assert r_pre_attr.status_code == 409

    # Attribute partner fault -> full refund issued -> subsequent dispute-refund MUST be rejected (409, no double refund!)
    attr = await client.post(
        f"/operations/orders/{o['id']}/attribute-undeliverable",
        headers=sup_h,
        json={"fault_attribution": "delivery_partner", "reason": "Dropped in transit"},
    )
    assert attr.status_code == 200 and attr.json()["refund_issued"] is True

    r_dup = await client.post(
        f"/operations/orders/{o['id']}/dispute-refund",
        headers=sup_h,
        json={"reason": "Second refund attempt"},
    )
    assert r_dup.status_code == 409

    # 2. FULL_PLAN subscription: price=1600 (1/20 = ₹80), per_meal_price=100 (different from 1/N)
    plan = (
        await client.post(
            "/subscriptions/plans",
            headers=kit_h,
            json={
                "title": "Discounted 20-Day Lunch",
                "plan_type": "monthly",
                "slots": ["Lunch"],
                "eligible_days": list(WEEKDAY_NAMES),
                "duration_days": 20,
                "price": "1600.00",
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
                "address_id": str(seed_base["address"].id),
                "payment_option": "full_plan",
                "start_date": ist_today().isoformat(),
            },
        )
    ).json()
    raw, h = sign_upi_webhook({"provider_reference": sub["payment_reference"], "status": "succeeded", "amount": "1600.00"})
    await client.post("/webhooks/upi", content=raw, headers=h)

    # Deliver meal #1 -> kitchen earns 80 - 12% = 70.40
    disp = (await client.post(f"/subscriptions/fulfilments/{sub['fulfilments'][0]['id']}/dispatch", headers=kit_h)).json()
    sub_order_id = disp["id"]
    await client.post(f"/orders/{sub_order_id}/kitchen/prepare", headers=kit_h)
    await client.post(f"/orders/{sub_order_id}/kitchen/ready", headers=kit_h)
    offer2 = (await client.get("/delivery/offers", headers=dp_h)).json()[0]
    await client.post(f"/delivery/offers/{offer2['id']}/accept", headers=dp_h)
    await client.post(f"/delivery/orders/{sub_order_id}/pickup", headers=dp_h)
    await client.post(f"/delivery/orders/{sub_order_id}/complete", headers=dp_h)

    # Dispute #1 for ₹40 (50% of ₹80 1/N share) with debit_kitchen=True -> reverses exactly ₹35.20
    d1 = await client.post(
        f"/operations/orders/{sub_order_id}/dispute-refund",
        headers=sup_h,
        json={"amount": "40.00", "reason": "Half meal spoiled", "debit_kitchen": True},
    )
    assert d1.status_code == 200 and d1.json()["ledger_debited"] is True
    ledger_mid = (await client.get("/ledger/kitchen/me", headers=kit_h)).json()
    assert Decimal(ledger_mid["total_refund_reversals"]) == Decimal("35.20")
    assert Decimal(ledger_mid["pending_payable_balance"]) == Decimal("35.20")

    # Dispute #2 for remaining ₹40 -> succeeds; Dispute #3 for ₹10 -> blocked (409, cannot drain shared ₹1600 pool!)
    d2 = await client.post(
        f"/operations/orders/{sub_order_id}/dispute-refund",
        headers=sup_h,
        json={"amount": "40.00", "reason": "Rest of meal spoiled", "debit_kitchen": True},
    )
    assert d2.status_code == 200

    d3 = await client.post(
        f"/operations/orders/{sub_order_id}/dispute-refund",
        headers=sup_h,
        json={"amount": "10.00", "reason": "Pool drain attempt", "debit_kitchen": False},
    )
    assert d3.status_code == 409

    # Manual admin negative adjustment MUST NOT inflate total_refund_reversals
    adj = await client.post(
        "/ledger/admin/adjustment",
        headers=adm_h,
        json={
            "kitchen_id": str(seed_base["kitchen"].id),
            "amount": "-15.00",
            "description": "Packaging fine",
        },
    )
    assert adj.status_code == 201

    ledger_final = (await client.get("/ledger/kitchen/me", headers=kit_h)).json()
    assert Decimal(ledger_final["total_refund_reversals"]) == Decimal("70.40")
    assert Decimal(ledger_final["total_adjustments"]) == Decimal("-85.40")


async def test_custom_meal_slots_validated_and_clocked_custom_slot_auto_dispatches(
    client, seed_base, fake_arq
):
    """Bug 2: Unscheduled custom slots rejected (422); custom slot with explicit time accepted and auto-dispatched."""
    cust_h, kit_h = seed_base["cust_h"], seed_base["kit_h"]
    item_id = str(seed_base["menu_item"].id)

    # Free-text slot without clock time rejected across kitchen ops, menu items, and subscription plans
    assert (await client.patch("/kitchen/ops", headers=kit_h, json={"meal_slots": ["Brunch"]})).status_code == 422
    assert (
        await client.post(
            "/kitchen/menu",
            headers=kit_h,
            json={
                "name": "Bad Slot Dish",
                "price": "120.00",
                "category": "Snacks",
                "cuisine": "South Indian",
                "meal_slots": ["Midnight"],
            },
        )
    ).status_code == 422
    assert (
        await client.patch(f"/kitchen/menu/{item_id}", headers=kit_h, json={"meal_slots": ["Teatime"]})
    ).status_code == 422
    assert (
        await client.post(
            "/subscriptions/plans",
            headers=kit_h,
            json={
                "title": "Bad Slot Plan",
                "plan_type": "daily",
                "slots": ["Brunch"],
                "eligible_days": list(WEEKDAY_NAMES),
                "duration_days": 1,
                "price": "150.00",
                "per_meal_price": "150.00",
            },
        )
    ).status_code == 422

    # Custom slot with explicit clock time succeeds and auto-dispatches inside its lead window
    assert (
        await client.patch("/kitchen/ops", headers=kit_h, json={"meal_slots": ["Lunch", "Brunch 11:00 AM"]})
    ).status_code == 200
    plan = (
        await client.post(
            "/subscriptions/plans",
            headers=kit_h,
            json={
                "title": "Brunch Daily Plan",
                "plan_type": "daily",
                "slots": ["Brunch 11:00 AM"],
                "eligible_days": list(WEEKDAY_NAMES),
                "duration_days": 1,
                "price": "180.00",
                "per_meal_price": "180.00",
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
    raw, h = sign_upi_webhook({"provider_reference": sub["payment_reference"], "status": "succeeded", "amount": "180.00"})
    await client.post("/webhooks/upi", content=raw, headers=h)

    too_early = datetime.combine(ist_today(), time(9, 0), tzinfo=IST)
    in_window = datetime.combine(ist_today(), time(10, 15), tzinfo=IST)
    assert await auto_dispatch_due_fulfilments({"redis": fake_arq}, now_ist=too_early) == 0
    assert await auto_dispatch_due_fulfilments({"redis": fake_arq}, now_ist=in_window) == 1


async def test_paused_subscription_auto_expires_releases_capacity_and_refunds(
    client, seed_base, db_session, fake_arq
):
    """Bug 4: Stale paused subscriptions auto-cancel via cron or overdue resume, refunding & freeing capacity."""
    adm_h, cust_h, kit_h = seed_base["admin_h"], seed_base["cust_h"], seed_base["kit_h"]
    addr_id = str(seed_base["address"].id)

    cfg_r = await client.patch(
        "/admin/config",
        headers=adm_h,
        json={"max_subscription_pause_days": 7, "reason": "Test 7-day pause cap"},
    )
    assert cfg_r.status_code == 200 and cfg_r.json()["max_subscription_pause_days"] == 7

    plan = (
        await client.post(
            "/subscriptions/plans",
            headers=kit_h,
            json={
                "title": "Cap-1 Pause Expiry Plan",
                "plan_type": "monthly",
                "slots": ["Lunch"],
                "eligible_days": list(WEEKDAY_NAMES),
                "duration_days": 20,
                "price": "2000.00",
                "per_meal_price": "100.00",
                "capacity": 1,
            },
        )
    ).json()

    # 1. Cron sweep expires subscription paused past 7 days
    sub1 = (
        await client.post(
            "/subscriptions",
            headers=cust_h,
            json={"plan_id": plan["id"], "address_id": addr_id, "payment_option": "full_plan"},
        )
    ).json()
    raw1, h1 = sign_upi_webhook({"provider_reference": sub1["payment_reference"], "status": "succeeded", "amount": "2000.00"})
    await client.post("/webhooks/upi", content=raw1, headers=h1)

    paused1 = (await client.post(f"/subscriptions/{sub1['id']}/pause-toggle", headers=cust_h)).json()
    assert paused1["status"] == SubscriptionStatus.PAUSED.value and paused1["paused_at"] is not None

    s1_row = (
        await db_session.execute(select(CustomerSubscription).where(CustomerSubscription.id == uuid.UUID(sub1["id"])))
    ).scalar_one()
    s1_row.paused_at = datetime.now(UTC) - timedelta(days=8)
    await db_session.commit()

    swept = await sweep_overdue_timers({"redis": fake_arq})
    assert swept["expired_paused_subscriptions"] == 1
    await fake_arq.run_immediate()

    refunds1 = (await client.get(f"/subscriptions/{sub1['id']}/refunds", headers=cust_h)).json()
    assert len(refunds1) == 1 and refunds1[0]["status"] == RefundStatus.COMPLETED.value
    assert Decimal(refunds1[0]["amount"]) == Decimal("2000.00")

    # Capacity=1 is now free for a new subscriber!
    sub2_resp = await client.post(
        "/subscriptions",
        headers=cust_h,
        json={"plan_id": plan["id"], "address_id": addr_id, "payment_option": "full_plan"},
    )
    assert sub2_resp.status_code == 201
    sub2 = sub2_resp.json()
    raw2, h2 = sign_upi_webhook({"provider_reference": sub2["payment_reference"], "status": "succeeded", "amount": "2000.00"})
    await client.post("/webhooks/upi", content=raw2, headers=h2)

    # 2. Attempting to resume after max_subscription_pause_days synchronously cancels & refunds (409)
    await client.post(f"/subscriptions/{sub2['id']}/pause-toggle", headers=cust_h)
    s2_row = (
        await db_session.execute(select(CustomerSubscription).where(CustomerSubscription.id == uuid.UUID(sub2["id"])))
    ).scalar_one()
    s2_row.paused_at = datetime.now(UTC) - timedelta(days=9)
    await db_session.commit()

    r_late_resume = await client.post(f"/subscriptions/{sub2['id']}/pause-toggle", headers=cust_h)
    assert r_late_resume.status_code == 409
    await fake_arq.run_immediate()
    refunds2 = (await client.get(f"/subscriptions/{sub2['id']}/refunds", headers=cust_h)).json()
    assert len(refunds2) == 1 and refunds2[0]["status"] == RefundStatus.COMPLETED.value


async def test_no_refund_ordinary_force_cancel_suspension_inflight_and_manual_dispatch_is_open(
    client, seed_base, db_session, fake_arq
):
    """Bugs 5 & 6 + manual dispatch is_open + Patch 11 schema columns."""
    adm_h, cust_h, kit_h, dp_h, sup_h = (
        seed_base["admin_h"],
        seed_base["cust_h"],
        seed_base["kit_h"],
        seed_base["dp_h"],
        seed_base["support_h"],
    )

    # Verify Patch 11 columns exist in PostgreSQL
    cols = (
        await db_session.execute(
            text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE (table_name = 'platform_config' AND column_name = 'max_subscription_pause_days') "
                "OR (table_name = 'customer_subscriptions' AND column_name = 'paused_at')"
            )
        )
    ).scalars().all()
    assert set(cols) == {"max_subscription_pause_days", "paused_at"}

    # Bug 5: Ordinary paid UPI order force-cancelled with issue_refund=False credits kitchen (never stranded)
    o_noref = await _place_and_pay_order(client, seed_base)
    await client.post(f"/orders/{o_noref['id']}/kitchen/prepare", headers=kit_h)
    fc = await client.post(
        f"/operations/orders/{o_noref['id']}/force-cancel",
        headers=sup_h,
        json={"reason": "Customer requested cancel after meal cooked", "issue_refund": False},
    )
    assert fc.status_code == 200
    assert fc.json()["refund_issued"] is False
    assert fc.json()["kitchen_credited"] is True
    ledger = (await client.get("/ledger/kitchen/me", headers=kit_h)).json()
    assert Decimal(ledger["pending_payable_balance"]) == Decimal("145.20")  # 165 - 12%
    assert ledger["completed_order_count"] == 1

    # Smaller issue: Manual subscription dispatch requires kitchen.is_open == True
    plan = (
        await client.post(
            "/subscriptions/plans",
            headers=kit_h,
            json={
                "title": "Open Guard Daily",
                "plan_type": "daily",
                "slots": ["Lunch"],
                "eligible_days": list(WEEKDAY_NAMES),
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

    await client.patch("/kitchen/ops", headers=kit_h, json={"is_open": False})
    kit_list = (await client.get("/subscriptions/kitchen/fulfilments", headers=kit_h)).json()
    assert kit_list[0]["can_dispatch"] is False
    assert (
        await client.post(f"/subscriptions/fulfilments/{sub['fulfilments'][0]['id']}/dispatch", headers=kit_h)
    ).status_code == 409
    await client.patch("/kitchen/ops", headers=kit_h, json={"is_open": True})

    # Bug 6a: prepare & ready reject FSSAI-lapsed kitchen (403)
    o_transit = await _place_and_pay_order(client, seed_base)
    k = (await db_session.execute(select(Kitchen).where(Kitchen.id == seed_base["kitchen"].id))).scalar_one()
    valid_fssai = k.fssai_valid_until
    k.fssai_valid_until = ist_today() - timedelta(days=1)
    await db_session.commit()
    assert (await client.post(f"/orders/{o_transit['id']}/kitchen/prepare", headers=kit_h)).status_code == 403

    k.fssai_valid_until = valid_fssai
    await db_session.commit()
    assert (await client.post(f"/orders/{o_transit['id']}/kitchen/prepare", headers=kit_h)).status_code == 200

    k.fssai_valid_until = ist_today() - timedelta(days=1)
    await db_session.commit()
    assert (await client.post(f"/orders/{o_transit['id']}/kitchen/ready", headers=kit_h)).status_code == 403

    k.fssai_valid_until = valid_fssai
    await db_session.commit()
    assert (await client.post(f"/orders/{o_transit['id']}/kitchen/ready", headers=kit_h)).status_code == 200
    offer = (await client.get("/delivery/offers", headers=dp_h)).json()[0]
    await client.post(f"/delivery/offers/{offer['id']}/accept", headers=dp_h)

    # Bug 6b: Kitchen suspension auto-cancels & refunds pre-pickup order B while preserving in-transit order A
    o_prep = await _place_and_pay_order(client, seed_base)
    await client.post(f"/orders/{o_prep['id']}/kitchen/prepare", headers=kit_h)

    susp = await client.post(
        f"/admin/kitchens/{seed_base['kitchen'].id}/suspend?is_active=false&reason=Hygiene+inspection",
        headers=adm_h,
    )
    assert susp.status_code == 200
    susp_body = susp.json()
    assert o_prep["id"] in susp_body["cancelled_order_ids"]
    assert o_transit["id"] in susp_body["active_delivery_order_ids"]

    await fake_arq.run_immediate()
    assert (await client.get(f"/orders/{o_prep['id']}", headers=cust_h)).json()["status"] == OrderStatus.CANCELLED.value
    prep_refunds = (await client.get(f"/orders/{o_prep['id']}/refunds", headers=cust_h)).json()
    assert len(prep_refunds) == 1 and prep_refunds[0]["status"] == RefundStatus.COMPLETED.value

    # In-transit order remains PARTNER_ASSIGNED so the rider can complete delivery
    assert (
        await client.get(f"/orders/{o_transit['id']}", headers=adm_h)
    ).json()["status"] == OrderStatus.PARTNER_ASSIGNED.value


async def test_customer_fault_undeliverable_credits_kitchen_zero_pausable_blocked_and_legacy_migration(
    client, seed_base, db_session, fake_arq
):
    """Customer-fault undeliverable credits kitchen (reversible on dispute), pause with 0 pausable returns 409, and Patch 11 data migration works on populated legacy rows."""
    cust_h, kit_h, dp_h, sup_h = (
        seed_base["cust_h"],
        seed_base["kit_h"],
        seed_base["dp_h"],
        seed_base["support_h"],
    )

    # 1. Ordinary paid UPI order marked UNDELIVERABLE with customer fault -> credits kitchen (₹145.20)
    o = await _place_and_pay_order(client, seed_base)
    await client.post(f"/orders/{o['id']}/kitchen/prepare", headers=kit_h)
    await client.post(f"/orders/{o['id']}/kitchen/ready", headers=kit_h)
    offer = (await client.get("/delivery/offers", headers=dp_h)).json()[0]
    await client.post(f"/delivery/offers/{offer['id']}/accept", headers=dp_h)
    await client.post(f"/delivery/orders/{o['id']}/pickup", headers=dp_h)
    await client.post(f"/delivery/orders/{o['id']}/undeliverable", headers=dp_h, json={"reason": "Customer unreachable"})

    attr = await client.post(
        f"/operations/orders/{o['id']}/attribute-undeliverable",
        headers=sup_h,
        json={"fault_attribution": "customer", "reason": "No answer after 3 calls"},
    )
    assert attr.status_code == 200
    assert attr.json()["refund_issued"] is False
    assert attr.json()["kitchen_credited"] is True

    ledger_after_attr = (await client.get("/ledger/kitchen/me", headers=kit_h)).json()
    assert Decimal(ledger_after_attr["pending_payable_balance"]) == Decimal("145.20")

    # Subsequent OQ-019 support exception dispute refund with debit_kitchen=True reverses the earned credit cleanly
    disp = await client.post(
        f"/operations/orders/{o['id']}/dispute-refund",
        headers=sup_h,
        json={"reason": "Goodwill exception after customer callback", "debit_kitchen": True},
    )
    assert disp.status_code == 200 and disp.json()["ledger_debited"] is True
    ledger_after_disp = (await client.get("/ledger/kitchen/me", headers=kit_h)).json()
    assert Decimal(ledger_after_disp["pending_payable_balance"]) == Decimal("0.00")

    # 2. Daily subscription whose single meal is already dispatched CANNOT be paused (409)
    daily_plan = (
        await client.post(
            "/subscriptions/plans",
            headers=kit_h,
            json={
                "title": "Single Dispatched Meal",
                "plan_type": "daily",
                "slots": ["Lunch"],
                "eligible_days": list(WEEKDAY_NAMES),
                "duration_days": 1,
                "price": "150.00",
                "per_meal_price": "150.00",
            },
        )
    ).json()
    sub_daily = (
        await client.post(
            "/subscriptions",
            headers=cust_h,
            json={
                "plan_id": daily_plan["id"],
                "address_id": str(seed_base["address"].id),
                "payment_option": "full_plan",
                "start_date": ist_today().isoformat(),
            },
        )
    ).json()
    raw, h = sign_upi_webhook({"provider_reference": sub_daily["payment_reference"], "status": "succeeded", "amount": "150.00"})
    await client.post("/webhooks/upi", content=raw, headers=h)
    await client.post(f"/subscriptions/fulfilments/{sub_daily['fulfilments'][0]['id']}/dispatch", headers=kit_h)

    r_pause_empty = await client.post(f"/subscriptions/{sub_daily['id']}/pause-toggle", headers=cust_h)
    assert r_pause_empty.status_code == 409

    # 3. Verify Patch 11 Alembic data migration on populated legacy upfront credit & drifted FSSAI date
    monthly_plan = (
        await client.post(
            "/subscriptions/plans",
            headers=kit_h,
            json={
                "title": "Legacy Migration 20-Day",
                "plan_type": "monthly",
                "slots": ["Lunch"],
                "eligible_days": list(WEEKDAY_NAMES),
                "duration_days": 20,
                "price": "2000.00",
                "per_meal_price": "100.00",
            },
        )
    ).json()
    sub_legacy = (
        await client.post(
            "/subscriptions",
            headers=cust_h,
            json={
                "plan_id": monthly_plan["id"],
                "address_id": str(seed_base["address"].id),
                "payment_option": "full_plan",
                "start_date": ist_today().isoformat(),
            },
        )
    ).json()
    raw_m, h_m = sign_upi_webhook({"provider_reference": sub_legacy["payment_reference"], "status": "succeeded", "amount": "2000.00"})
    await client.post("/webhooks/upi", content=raw_m, headers=h_m)

    # Mark 1 of 20 meals delivered and seed a pre-Patch-10 upfront ledger credit (order_id=None, idempotency_key=None)
    first_f = (
        await db_session.execute(
            select(SubscriptionFulfilment).where(
                SubscriptionFulfilment.id == uuid.UUID(sub_legacy["fulfilments"][0]["id"])
            )
        )
    ).scalar_one()
    first_f.status = FulfilmentStatus.DELIVERED

    legacy_entry = KitchenLedgerEntry(
        kitchen_id=seed_base["kitchen"].id,
        order_id=None,
        subscription_id=uuid.UUID(sub_legacy["id"]),
        entry_type=LedgerEntryType.CUSTOMER_MEAL_SUBSCRIPTION,
        description="Legacy pre-Patch-10 upfront subscription credit",
        gross_amount=Decimal("2000.00"),
        commission_amount=Decimal("240.00"),
        adjustment_amount=Decimal("0.00"),
        net_amount=Decimal("1760.00"),
        payout_status=PayoutStatus.PENDING,
        idempotency_key=None,
    )
    db_session.add(legacy_entry)

    # Attach verified FSSAI doc expiring in 180 days (kitchen currently has +365 days, no admin override audit)
    verified_doc_date = ist_today() + timedelta(days=180)
    app_rec = (
        await db_session.execute(
            select(KitchenApplication).where(KitchenApplication.kitchen_id == seed_base["kitchen"].id)
        )
    ).scalar_one()
    db_session.add(
        VerificationDocument(
            application_id=app_rec.id,
            doc_type=DocumentType.FSSAI_LICENCE,
            file_key="docs/verified_fssai_legacy.pdf",
            valid_until=verified_doc_date,
            verification_status=DocumentVerificationStatus.VERIFIED,
            reviewed_by=seed_base["admin"].id,
            reviewed_at=datetime.now(UTC),
        )
    )
    await db_session.commit()
    legacy_entry_id = legacy_entry.id
    kitchen_id = seed_base["kitchen"].id

    def _alembic_downgrade(connection) -> None:
        cfg = Config("alembic.ini")
        cfg.attributes["connection"] = connection
        command.downgrade(cfg, "f6a7b8c9d0e1")

    def _alembic_upgrade(connection) -> None:
        cfg = Config("alembic.ini")
        cfg.attributes["connection"] = connection
        command.upgrade(cfg, "head")

    try:
        async with test_engine.begin() as conn:
            await conn.run_sync(_alembic_downgrade)
        async with test_engine.begin() as conn:
            await conn.run_sync(_alembic_upgrade)
    finally:
        async with test_engine.begin() as conn:
            await conn.run_sync(_alembic_upgrade)

    db_session.expire_all()
    rev_entry = (
        await db_session.execute(
            select(KitchenLedgerEntry).where(
                KitchenLedgerEntry.idempotency_key == f"legacy_sub_unearned_reversal:{legacy_entry_id}"
            )
        )
    ).scalar_one()
    assert rev_entry.gross_amount == Decimal("-1900.00")
    assert rev_entry.commission_amount == Decimal("-228.00")
    assert rev_entry.net_amount == Decimal("-1672.00")

    synced_kitchen = (
        await db_session.execute(select(Kitchen).where(Kitchen.id == kitchen_id))
    ).scalar_one()
    assert synced_kitchen.fssai_valid_until == verified_doc_date

    sync_audit = (
        await db_session.execute(
            select(AuditLog).where(
                AuditLog.action == "kitchen.fssai_synced_from_verified_doc",
                AuditLog.target_id == str(kitchen_id),
            )
        )
    ).scalars().first()
    assert sync_audit is not None