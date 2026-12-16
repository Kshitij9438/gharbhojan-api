from datetime import date
from decimal import Decimal

from app.domain.geo import ist_today
from tests.conftest import sign_upi_webhook


async def test_subscriptions_payment_gate_eligible_days_and_cancellation_reversal(client, seed_base, fake_arq):
    cust_h, kit_h = seed_base["cust_h"], seed_base["kit_h"]
    addr_id = str(seed_base["address"].id)

    # Non-daily/non-monthly plan rejected (FR-051)
    bad_plan = await client.post(
        "/subscriptions/plans",
        headers=kit_h,
        json={
            "title": "Weekly Plan",
            "plan_type": "monthly",
            "slots": ["Lunch"],
            "duration_days": 7,
            "price": "900.00",
            "per_meal_price": "130.00",
        },
    )
    assert bad_plan.status_code == 422

    # Valid Mon-Fri monthly plan
    plan = (
        await client.post(
            "/subscriptions/plans",
            headers=kit_h,
            json={
                "title": "Mon-Fri Lunch (20 Days)",
                "plan_type": "monthly",
                "slots": ["Lunch"],
                "eligible_days": ["Mon", "Tue", "Wed", "Thu", "Fri"],
                "duration_days": 20,
                "price": "2000.00",
                "per_meal_price": "100.00",
            },
        )
    ).json()

    # Past start_date & out-of-radius address rejected
    assert (
        await client.post(
            "/subscriptions",
            headers=cust_h,
            json={"plan_id": plan["id"], "address_id": addr_id, "payment_option": "per_meal", "start_date": "2020-01-01"},
        )
    ).status_code == 422

    far_addr = (
        await client.post(
            "/auth/addresses",
            headers=cust_h,
            json={
                "label": "Far",
                "line1": "ITPL Main Road",
                "area": "Whitefield",
                "city": "Bengaluru",
                "pincode": "560066",
                "latitude": "12.969800",
                "longitude": "77.750000",
            },
        )
    ).json()
    assert (
        await client.post(
            "/subscriptions",
            headers=cust_h,
            json={"plan_id": plan["id"], "address_id": far_addr["id"], "payment_option": "per_meal"},
        )
    ).status_code == 400

    # Full-plan subscription starts pending_payment with zero kitchen ledger credit
    sub = (
        await client.post(
            "/subscriptions",
            headers=cust_h,
            json={"plan_id": plan["id"], "address_id": addr_id, "payment_option": "full_plan"},
        )
    ).json()
    assert sub["status"] == "pending_payment"
    assert len(sub["fulfilments"]) == 20
    assert all(date.fromisoformat(f["scheduled_date"]).weekday() < 5 for f in sub["fulfilments"])

    before_bal = Decimal((await client.get("/ledger/kitchen/me", headers=kit_h)).json()["pending_payable_balance"])
    assert before_bal == Decimal("0.00")

    # Verified UPI webhook activates subscription WITHOUT upfront unearned kitchen credit
    raw, h = sign_upi_webhook({"provider_reference": sub["payment_reference"], "status": "succeeded", "amount": "2000.00"})
    wh = await client.post("/webhooks/upi", content=raw, headers=h)
    assert wh.status_code == 200 and wh.json()["subscription_status"] == "active"

    paid_bal = Decimal((await client.get("/ledger/kitchen/me", headers=kit_h)).json()["pending_payable_balance"])
    assert paid_bal == Decimal("0.00")

    # Cancel -> pro-rata refund completed + kitchen ledger stays 0.00
    can = await client.post(f"/subscriptions/{sub['id']}/cancel", headers=cust_h)
    assert can.status_code == 200 and can.json()["refund_initiated"] is True
    await fake_arq.run_immediate()

    refunds = (await client.get(f"/subscriptions/{sub['id']}/refunds", headers=cust_h)).json()
    assert refunds[0]["status"] == "completed" and Decimal(refunds[0]["amount"]) == Decimal("2000.00")

    after_bal = Decimal((await client.get("/ledger/kitchen/me", headers=kit_h)).json()["pending_payable_balance"])
    assert after_bal == Decimal("0.00")


async def test_platform_fee_deduction_and_manual_adjustment_in_payout(client, seed_base):
    cust_h, kit_h, adm_h, dp_h = (
        seed_base["cust_h"],
        seed_base["kit_h"],
        seed_base["admin_h"],
        seed_base["dp_h"],
    )
    kitchen_id = str(seed_base["kitchen"].id)

    plan = (
        await client.post(
            "/subscriptions/plans",
            headers=kit_h,
            json={
                "title": "Daily Meal",
                "plan_type": "daily",
                "slots": ["Lunch"],
                "eligible_days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
                "duration_days": 1,
                "price": "1000.00",
                "per_meal_price": "1000.00",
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
    raw, h = sign_upi_webhook({"provider_reference": sub["payment_reference"], "status": "succeeded", "amount": "1000.00"})
    await client.post("/webhooks/upi", content=raw, headers=h)

    # Deliver today's meal -> kitchen earns 1000 - 12% = 880.00 upon delivery
    disp = (await client.post(f"/subscriptions/fulfilments/{sub['fulfilments'][0]['id']}/dispatch", headers=kit_h)).json()
    order_id = disp["id"]
    await client.post(f"/orders/{order_id}/kitchen/prepare", headers=kit_h)
    await client.post(f"/orders/{order_id}/kitchen/ready", headers=kit_h)
    offer = (await client.get("/delivery/offers", headers=dp_h)).json()[0]
    await client.post(f"/delivery/offers/{offer['id']}/accept", headers=dp_h)
    await client.post(f"/delivery/orders/{order_id}/pickup", headers=dp_h)
    await client.post(f"/delivery/orders/{order_id}/complete", headers=dp_h)

    # Platform fee of 300.00 enters as PENDING negative
    fee = await client.post(
        "/ledger/admin/platform-fee",
        headers=adm_h,
        json={"kitchen_id": kitchen_id, "amount": "300.00", "description": "Monthly platform fee"},
    )
    assert fee.status_code == 201 and fee.json()["payout_status"] == "pending"

    # FR-087: Manual goodwill adjustment +20.00 -> net payable = 880 - 300 + 20 = 600.00
    adj = await client.post(
        "/ledger/admin/adjustment",
        headers=adm_h,
        json={"kitchen_id": kitchen_id, "amount": "20.00", "description": "Packaging bonus"},
    )
    assert adj.status_code == 201

    settle = await client.post(
        "/ledger/admin/settle-payout",
        headers=adm_h,
        json={"kitchen_id": kitchen_id, "provider_reference": "PAYOUT_TEST_001"},
    )
    assert settle.status_code == 201 and Decimal(settle.json()["amount"]) == Decimal("600.00")

    summary = (await client.get("/ledger/kitchen/me", headers=kit_h)).json()
    assert Decimal(summary["pending_payable_balance"]) == Decimal("0.00")
    assert Decimal(summary["settled_payout_total"]) == Decimal("600.00")
    assert summary["completed_order_count"] == 1