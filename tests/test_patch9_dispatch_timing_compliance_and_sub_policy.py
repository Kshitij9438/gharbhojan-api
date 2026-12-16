from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
import uuid

from sqlalchemy import select

from app.domain.geo import IST, WEEKDAY_NAMES, ist_today
from app.models import (
    Kitchen,
    KitchenIncident,
    Order,
    OrderStatus,
    PaymentStatus,
    SubscriptionFulfilment,
    SubscriptionStatus,
)
from app.workers.tasks import (
    auto_dispatch_due_fulfilments,
    expire_unaccepted_order,
    expire_unpaid_fulfilment,
)
from tests.conftest import sign_upi_webhook


async def test_auto_dispatch_respects_slot_window_hours_and_no_sub_timeout_incident(
    client, seed_base, db_session, fake_arq
):
    """Bug 1: Midnight does NOT dispatch; Lunch lead window dispatches; manual timeout skips KitchenIncident."""
    adm_h, cust_h, kit_h = seed_base["admin_h"], seed_base["cust_h"], seed_base["kit_h"]
    await client.patch(
        "/admin/config",
        headers=adm_h,
        json={"subscription_auto_confirm": False, "reason": "Test manual accept timing"},
    )
    await client.patch(
        "/kitchen/ops",
        headers=kit_h,
        json={"operating_hours": "08:00 AM - 09:30 PM"},
    )

    plan = (
        await client.post(
            "/subscriptions/plans",
            headers=kit_h,
            json={
                "title": "Lunch & Dinner Daily",
                "plan_type": "daily",
                "slots": ["Lunch", "Dinner"],
                "eligible_days": list(WEEKDAY_NAMES),
                "duration_days": 1,
                "price": "300.00",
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
    raw, h = sign_upi_webhook({"provider_reference": sub["payment_reference"], "status": "succeeded", "amount": "300.00"})
    await client.post("/webhooks/upi", content=raw, headers=h)

    # 00:01 AM IST -> NOTHING dispatched
    midnight_ist = datetime.combine(ist_today(), time(0, 1), tzinfo=IST)
    assert await auto_dispatch_due_fulfilments({"redis": fake_arq}, now_ist=midnight_ist) == 0

    # 11:45 AM IST -> ONLY Lunch dispatched (Dinner stays undispatched until evening window)
    lunch_ist = datetime.combine(ist_today(), time(11, 45), tzinfo=IST)
    assert await auto_dispatch_due_fulfilments({"redis": fake_arq}, now_ist=lunch_ist) == 1

    mine = (await client.get("/subscriptions/mine", headers=cust_h)).json()[0]
    lunch_f = next(f for f in mine["fulfilments"] if f["meal_slot"] == "Lunch")
    dinner_f = next(f for f in mine["fulfilments"] if f["meal_slot"] == "Dinner")
    assert lunch_f["order_id"] is not None and dinner_f["order_id"] is None

    # Force acceptance timeout on Lunch subscription order -> refunds ₹150, does NOT create KitchenIncident!
    ord_row = (await db_session.execute(select(Order).where(Order.id == uuid.UUID(lunch_f["order_id"])))).scalar_one()
    ord_row.acceptance_deadline_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    await db_session.commit()

    assert await expire_unaccepted_order({"redis": fake_arq}, lunch_f["order_id"]) == "rejected"
    incidents = (await db_session.execute(select(KitchenIncident))).scalars().all()
    assert incidents == []

    await fake_arq.run_immediate()
    refunds = (await client.get(f"/subscriptions/{sub['id']}/refunds", headers=cust_h)).json()
    assert len(refunds) == 1 and Decimal(refunds[0]["amount"]) == Decimal("150.00")


async def test_skip_full_plan_refunds_on_completion_and_pause_resume_extends_plan_and_holds_capacity(
    client, seed_base, db_session, fake_arq
):
    """Bugs 3 & 4: Skip refunds even on COMPLETED plan; pause holds capacity & resume extends past days."""
    cust_h, kit_h = seed_base["cust_h"], seed_base["kit_h"]
    addr_id = str(seed_base["address"].id)

    # Bug 4: Plan with slot or day outside kitchen config rejected (422)
    await client.patch("/kitchen/ops", headers=kit_h, json={"meal_slots": ["Lunch"], "operating_days": ["Mon", "Tue", "Wed", "Thu", "Fri"]})
    assert (
        await client.post(
            "/subscriptions/plans",
            headers=kit_h,
            json={
                "title": "Invalid Slot Plan",
                "plan_type": "daily",
                "slots": ["Dinner"],
                "eligible_days": ["Mon"],
                "duration_days": 1,
                "price": "150.00",
                "per_meal_price": "150.00",
            },
        )
    ).status_code == 422
    assert (
        await client.post(
            "/subscriptions/plans",
            headers=kit_h,
            json={
                "title": "Invalid Day Plan",
                "plan_type": "daily",
                "slots": ["Lunch"],
                "eligible_days": ["Sun"],
                "duration_days": 1,
                "price": "150.00",
                "per_meal_price": "150.00",
            },
        )
    ).status_code == 422

    # Restore all days & create capacity=1 daily plan
    await client.patch("/kitchen/ops", headers=kit_h, json={"operating_days": list(WEEKDAY_NAMES)})
    plan = (
        await client.post(
            "/subscriptions/plans",
            headers=kit_h,
            json={
                "title": "Cap-1 Daily Lunch",
                "plan_type": "daily",
                "slots": ["Lunch"],
                "eligible_days": list(WEEKDAY_NAMES),
                "duration_days": 1,
                "price": "100.00",
                "per_meal_price": "100.00",
                "capacity": 1,
            },
        )
    ).json()

    sub = (
        await client.post(
            "/subscriptions",
            headers=cust_h,
            json={"plan_id": plan["id"], "address_id": addr_id, "payment_option": "full_plan", "start_date": ist_today().isoformat()},
        )
    ).json()
    raw, h = sign_upi_webhook({"provider_reference": sub["payment_reference"], "status": "succeeded", "amount": "100.00"})
    await client.post("/webhooks/upi", content=raw, headers=h)

    # Pause -> capacity=1 still blocks a second subscriber while paused!
    paused = (await client.post(f"/subscriptions/{sub['id']}/pause-toggle", headers=cust_h)).json()
    assert paused["status"] == SubscriptionStatus.PAUSED.value
    assert (
        await client.post(
            "/subscriptions",
            headers=cust_h,
            json={"plan_id": plan["id"], "address_id": addr_id, "payment_option": "full_plan"},
        )
    ).status_code == 409

    # Simulate 2 days passing while paused -> resume extends fulfilment forward to >= today_ist (NOT missed!)
    f_row = (
        await db_session.execute(
            select(SubscriptionFulfilment).where(SubscriptionFulfilment.id == uuid.UUID(paused["fulfilments"][0]["id"]))
        )
    ).scalar_one()
    f_row.scheduled_date = ist_today() - timedelta(days=2)
    await db_session.commit()

    resumed = (await client.post(f"/subscriptions/{sub['id']}/pause-toggle", headers=cust_h)).json()
    assert resumed["status"] == SubscriptionStatus.ACTIVE.value
    assert resumed["fulfilments"][0]["status"] == "scheduled"
    assert resumed["fulfilments"][0]["scheduled_date"] >= ist_today().isoformat()

    # Skip the single meal -> plan transitions to COMPLETED AND immediately refunds ₹100 + reverses ₹88 ledger!
    skipped = (await client.post(f"/subscriptions/{sub['id']}/skip-next", headers=cust_h)).json()
    assert skipped["status"] == SubscriptionStatus.COMPLETED.value
    assert skipped["refund_initiated"] is True

    await fake_arq.run_immediate()
    refunds = (await client.get(f"/subscriptions/{sub['id']}/refunds", headers=cust_h)).json()
    assert len(refunds) == 1 and Decimal(refunds[0]["amount"]) == Decimal("100.00")
    ledger = (await client.get("/ledger/kitchen/me", headers=kit_h)).json()
    assert Decimal(ledger["pending_payable_balance"]) == Decimal("0.00")


async def test_fssai_compliance_queue_per_meal_upi_expiry_and_no_refund_force_cancel(
    client, seed_base, db_session, fake_arq
):
    """Bug 2, Bug 5 & Smaller issues: FSSAI compliance review/update, per-meal UPI expiry, explicit no-refund cancel."""
    adm_h, cust_h, kit_h, sup_h = (
        seed_base["admin_h"],
        seed_base["cust_h"],
        seed_base["kit_h"],
        seed_base["support_h"],
    )

    # Bug 2: Kitchen with null fssai_valid_until appears in compliance review and is blocked from manual dispatch
    k = (await db_session.execute(select(Kitchen).where(Kitchen.id == seed_base["kitchen"].id))).scalar_one()
    k.fssai_valid_until = None
    await db_session.commit()

    review = (await client.get("/admin/kitchens/compliance-review", headers=adm_h)).json()
    assert len(review) == 1 and review[0]["compliance_issue"] == "missing_fssai_valid_until"

    # Admin updates FSSAI with audit trail -> compliance review clears
    next_year = (ist_today() + timedelta(days=365)).isoformat()
    upd = await client.patch(
        f"/admin/kitchens/{k.id}/fssai",
        headers=adm_h,
        json={"fssai_valid_until": next_year, "reason": "Verified renewed certificate"},
    )
    assert upd.status_code == 200
    assert (await client.get("/admin/kitchens/compliance-review", headers=adm_h)).json() == []

    # Smaller issue: Per-meal UPI payment expires after deadline & late webhook auto-refunds
    plan = (
        await client.post(
            "/subscriptions/plans",
            headers=kit_h,
            json={
                "title": "Per-Meal Expiry Test",
                "plan_type": "daily",
                "slots": ["Lunch"],
                "eligible_days": list(WEEKDAY_NAMES),
                "duration_days": 1,
                "price": "130.00",
                "per_meal_price": "130.00",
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
                "payment_option": "per_meal",
                "start_date": ist_today().isoformat(),
            },
        )
    ).json()
    fid = sub["fulfilments"][0]["id"]
    pay = (
        await client.post(f"/subscriptions/{sub['id']}/fulfilments/{fid}/pay", headers=cust_h, json={"method": "upi"})
    ).json()
    assert pay["fulfilment"]["payment_deadline_at"] is not None

    f_row = (await db_session.execute(select(SubscriptionFulfilment).where(SubscriptionFulfilment.id == uuid.UUID(fid)))).scalar_one()
    f_row.payment_deadline_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    await db_session.commit()

    assert await expire_unpaid_fulfilment({"redis": fake_arq}, fid) == "expired"
    mine = (await client.get("/subscriptions/mine", headers=cust_h)).json()[0]
    assert mine["fulfilments"][0]["payment_status"] == PaymentStatus.EXPIRED.value

    # Bug 5: Full-plan force-cancel with issue_refund=False retains kitchen credit & logs explicit event
    sub_full = (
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
    raw, h = sign_upi_webhook({"provider_reference": sub_full["payment_reference"], "status": "succeeded", "amount": "130.00"})
    await client.post("/webhooks/upi", content=raw, headers=h)

    disp = (await client.post(f"/subscriptions/fulfilments/{sub_full['fulfilments'][0]['id']}/dispatch", headers=kit_h)).json()
    fc = await client.post(
        f"/operations/orders/{disp['id']}/force-cancel",
        headers=sup_h,
        json={"reason": "Customer requested cancellation after meal cooked", "issue_refund": False},
    )
    assert fc.status_code == 200 and fc.json()["refund_issued"] is False
    ledger = (await client.get("/ledger/kitchen/me", headers=kit_h)).json()
    assert Decimal(ledger["pending_payable_balance"]) == Decimal("114.40")  # 130 - 12% retained