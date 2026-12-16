from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

from sqlalchemy import delete, select

from app.domain.geo import WEEKDAY_NAMES, ist_now, ist_today
from app.models import (
    DeliveryOffer,
    FulfilmentStatus,
    OrderStatus,
    PlatformConfig,
    SubscriptionFulfilment,
)
from app.workers.tasks import expire_delivery_offer, sweep_overdue_timers
from tests.conftest import sign_upi_webhook


async def test_fresh_db_discovery_without_platform_config_row(client, seed_base, db_session):
    """Bug 1: Discovery must not 500 if platform_config table is empty."""
    await db_session.execute(delete(PlatformConfig))
    await db_session.commit()

    r = await client.get("/customer/kitchens?lat=12.9784&lng=77.6408")
    assert r.status_code == 200 and len(r.json()) == 1


async def test_subscription_early_dispatch_blocked_missed_meal_refund_and_skipped_cancel_value(
    client, seed_base, db_session, fake_arq
):
    """Bugs 2, 3, 4: No early dispatch, missed past meals auto-refund, skipped meals refunded on cancel."""
    cust_h, kit_h, dp_h = seed_base["cust_h"], seed_base["kit_h"], seed_base["dp_h"]
    addr_id = str(seed_base["address"].id)

    # 20-day full-plan subscription starting tomorrow
    plan = (
        await client.post(
            "/subscriptions/plans",
            headers=kit_h,
            json={
                "title": "Full Plan 20-Day Tiffin",
                "plan_type": "monthly",
                "slots": ["Lunch"],
                "eligible_days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
                "duration_days": 20,
                "price": "2000.00",
                "per_meal_price": "100.00",
            },
        )
    ).json()

    tomorrow = (ist_today() + timedelta(days=1)).isoformat()
    sub = (
        await client.post(
            "/subscriptions",
            headers=cust_h,
            json={"plan_id": plan["id"], "address_id": addr_id, "payment_option": "full_plan", "start_date": tomorrow},
        )
    ).json()
    raw, h = sign_upi_webhook({"provider_reference": sub["payment_reference"], "status": "succeeded", "amount": "2000.00"})
    assert (await client.post("/webhooks/upi", content=raw, headers=h)).status_code == 200

    first_fid = sub["fulfilments"][0]["id"]
    second_fid = sub["fulfilments"][1]["id"]

    # Bug 2: Cannot dispatch tomorrow's meal early
    assert (await client.post(f"/subscriptions/fulfilments/{first_fid}/dispatch", headers=kit_h)).status_code == 409

    # Bug 3: Move 1st fulfilment into the past -> cron marks MISSED, refunds ₹100.00 & reverses ledger
    f1 = (await db_session.execute(select(SubscriptionFulfilment).where(SubscriptionFulfilment.id == uuid.UUID(first_fid)))).scalar_one()
    f1.scheduled_date = ist_today() - timedelta(days=1)
    await db_session.commit()

    swept = await sweep_overdue_timers({"redis": fake_arq})
    assert swept["missed_fulfilments"] == 1
    await fake_arq.run_immediate()

    refunds_after_miss = (await client.get(f"/subscriptions/{sub['id']}/refunds", headers=cust_h)).json()
    assert len(refunds_after_miss) == 1 and Decimal(refunds_after_miss[0]["amount"]) == Decimal("100.00")

    # Bug 4: Skip 2nd meal (value ₹100), then cancel -> remaining 18 scheduled + 1 skipped = 19/20 = ₹1900 refunded!
    await client.post(f"/subscriptions/{sub['id']}/skip-next", headers=cust_h)
    can = await client.post(f"/subscriptions/{sub['id']}/cancel", headers=cust_h)
    assert can.status_code == 200 and can.json()["refund_initiated"] is True
    await fake_arq.run_immediate()

    all_refunds = (await client.get(f"/subscriptions/{sub['id']}/refunds", headers=cust_h)).json()
    total_refunded = sum(Decimal(r["amount"]) for r in all_refunds if r["status"] == "completed")
    assert total_refunded == Decimal("2000.00")

    # Kitchen ledger fully reversed back to 0.00 (1760 - 88 - 1672 = 0.00)
    ledger = (await client.get("/ledger/kitchen/me", headers=kit_h)).json()
    assert Decimal(ledger["pending_payable_balance"]) == Decimal("0.00")

    # Bug 2: Verify FULL_PLAN delivered through partner does NOT double-credit kitchen ledger
    plan_daily = (
        await client.post(
            "/subscriptions/plans",
            headers=kit_h,
            json={
                "title": "Full Plan Daily",
                "plan_type": "daily",
                "slots": ["Lunch"],
                "eligible_days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
                "duration_days": 1,
                "price": "200.00",
                "per_meal_price": "200.00",
            },
        )
    ).json()
    sub_today = (
        await client.post(
            "/subscriptions",
            headers=cust_h,
            json={
                "plan_id": plan_daily["id"],
                "address_id": addr_id,
                "payment_option": "full_plan",
                "start_date": ist_today().isoformat(),
            },
        )
    ).json()
    raw2, h2 = sign_upi_webhook({"provider_reference": sub_today["payment_reference"], "status": "succeeded", "amount": "200.00"})
    await client.post("/webhooks/upi", content=raw2, headers=h2)
    bal_after_pay = Decimal((await client.get("/ledger/kitchen/me", headers=kit_h)).json()["pending_payable_balance"])
    assert bal_after_pay == Decimal("176.00")

    disp = await client.post(f"/subscriptions/fulfilments/{sub_today['fulfilments'][0]['id']}/dispatch", headers=kit_h)
    order_id = disp.json()["id"]
    await client.post(f"/orders/{order_id}/kitchen/prepare", headers=kit_h)
    await client.post(f"/orders/{order_id}/kitchen/ready", headers=kit_h)
    offer = (await client.get("/delivery/offers", headers=dp_h)).json()[0]
    await client.post(f"/delivery/offers/{offer['id']}/accept", headers=dp_h)
    await client.post(f"/delivery/orders/{order_id}/pickup", headers=dp_h)
    await client.post(f"/delivery/orders/{order_id}/complete", headers=dp_h)

    bal_after_deliv = Decimal((await client.get("/ledger/kitchen/me", headers=kit_h)).json()["pending_payable_balance"])
    assert bal_after_deliv == Decimal("176.00")  # No double credit!


async def test_force_cancel_undeliverable_blocked_partner_suspension_mid_delivery_and_dispatch_retry(
    client, seed_base, db_session, fake_arq
):
    """Bugs 5, 6, 8: Force-cancel blocks UNDELIVERABLE, expired-offer retry + escalation, mid-delivery suspension."""
    adm_h, cust_h, kit_h, dp_h, sup_h = (
        seed_base["admin_h"],
        seed_base["cust_h"],
        seed_base["kit_h"],
        seed_base["dp_h"],
        seed_base["support_h"],
    )

    # Create ready order -> partner receives offer #1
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

    # Bug 6: Offer #1 expires -> same partner gets retry offer #2 (instead of dead-ending)
    offer1 = (await client.get("/delivery/offers", headers=dp_h)).json()[0]
    o1_row = (await db_session.execute(select(DeliveryOffer).where(DeliveryOffer.id == uuid.UUID(offer1["id"])))).scalar_one()
    o1_row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    await db_session.commit()

    assert await expire_delivery_offer({"redis": fake_arq}, offer1["id"]) == "expired_and_retried"
    offers_after = (await client.get("/delivery/offers", headers=dp_h)).json()
    assert len(offers_after) == 1 and offers_after[0]["id"] != offer1["id"]

    # Bug 8: Accept -> Pickup -> Admin suspends partner mid-delivery -> order moves to UNDELIVERABLE
    await client.post(f"/delivery/offers/{offers_after[0]['id']}/accept", headers=dp_h)
    await client.post(f"/delivery/orders/{o['id']}/pickup", headers=dp_h)
    susp = await client.patch(
        f"/admin/users/{seed_base['partner'].id}/status",
        headers=adm_h,
        json={"status": "suspended", "reason": "Safety report mid-run"},
    )
    assert susp.status_code == 200
    ord_after = (await client.get(f"/orders/{o['id']}", headers=adm_h)).json()
    assert ord_after["status"] == OrderStatus.UNDELIVERABLE.value

    # Bug 5: Force-cancel MUST reject UNDELIVERABLE orders (409) so fault attribution is never skipped
    r_fc = await client.post(
        f"/operations/orders/{o['id']}/force-cancel",
        headers=sup_h,
        json={"reason": "Trying to bypass attribution", "issue_refund": True},
    )
    assert r_fc.status_code == 409


async def test_fssai_doc_requires_valid_until_and_order_hours_and_slots_enforced(client, seed_base):
    """Bug 7 & FR-016/FR-019/FR-034: FSSAI doc requires valid_until; operating days, hours & slots enforced."""
    cust_h, kit_h = seed_base["cust_h"], seed_base["kit_h"]
    kitchen_id = str(seed_base["kitchen"].id)
    addr_id = str(seed_base["address"].id)
    item_id = str(seed_base["menu_item"].id)

    # Bug 7: Uploading fssai_licence without valid_until rejected (422)
    r_no_date = await client.post(
        "/kitchen/application/documents",
        headers=kit_h,
        json={"doc_type": "fssai_licence", "file_key": "docs/fssai.pdf"},
    )
    assert r_no_date.status_code == 422

    # FR-016: Restrict operating_days to exclude today -> immediate order rejected (400)
    today_name = WEEKDAY_NAMES[ist_today().weekday()]
    other_days = [d for d in WEEKDAY_NAMES if d != today_name]
    await client.patch("/kitchen/ops", headers=kit_h, json={"operating_days": other_days})
    r_closed_day = await client.post(
        "/orders",
        headers=cust_h,
        json={"kitchen_id": kitchen_id, "address_id": addr_id, "items": [{"menu_item_id": item_id, "quantity": 1}]},
    )
    assert r_closed_day.status_code == 400 and "does not operate" in r_closed_day.text

    # Restore all days, set operating_hours to a 1-minute window 2 hours ago -> immediate order rejected
    past_hour = (ist_now() - timedelta(hours=2)).strftime("%H:%M")
    past_hour_end = (ist_now() - timedelta(hours=2) + timedelta(minutes=1)).strftime("%H:%M")
    await client.patch(
        "/kitchen/ops",
        headers=kit_h,
        json={"operating_days": list(WEEKDAY_NAMES), "operating_hours": f"{past_hour} - {past_hour_end}"},
    )
    r_after_hours = await client.post(
        "/orders",
        headers=cust_h,
        json={"kitchen_id": kitchen_id, "address_id": addr_id, "items": [{"menu_item_id": item_id, "quantity": 1}]},
    )
    assert r_after_hours.status_code == 400 and "outside operating hours" in r_after_hours.text

    # FR-019: Invalid scheduled_slot rejected for pre-order
    tomorrow = (ist_today() + timedelta(days=1)).isoformat()
    r_bad_slot = await client.post(
        "/orders",
        headers=cust_h,
        json={
            "kitchen_id": kitchen_id,
            "address_id": addr_id,
            "order_type": "preorder",
            "scheduled_slot": "Midnight Snack",
            "scheduled_date": tomorrow,
            "items": [{"menu_item_id": item_id, "quantity": 1}],
        },
    )
    assert r_bad_slot.status_code == 400 and "not supported" in r_bad_slot.text