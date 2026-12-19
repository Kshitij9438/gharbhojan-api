from datetime import datetime, time, timedelta
from decimal import Decimal

from app.domain.geo import IST, WEEKDAY_NAMES, ist_today
from app.workers.tasks import send_upcoming_meal_reminders
from tests.conftest import sign_upi_webhook


async def test_subscription_meals_count_toward_daily_capacity_without_double_counting(
    client, seed_base
):
    """FR-017: Undispatched subscription meals count toward daily_capacity and are not double-counted after dispatch."""
    cust_h, kit_h = seed_base["cust_h"], seed_base["kit_h"]
    kitchen_id = str(seed_base["kitchen"].id)
    addr_id = str(seed_base["address"].id)
    item_id = str(seed_base["menu_item"].id)
    today = ist_today()
    tomorrow = today + timedelta(days=1)

    # Set daily_capacity = 1
    assert (await client.patch("/kitchen/ops", headers=kit_h, json={"daily_capacity": 1})).status_code == 200

    plan = (
        await client.post(
            "/subscriptions/plans",
            headers=kit_h,
            json={
                "title": "Capacity Test Daily Lunch",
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
                "address_id": addr_id,
                "payment_option": "full_plan",
                "start_date": today.isoformat(),
            },
        )
    ).json()
    raw, h = sign_upi_webhook(
        {"provider_reference": sub["payment_reference"], "status": "succeeded", "amount": "150.00"}
    )
    assert (await client.post("/webhooks/upi", content=raw, headers=h)).status_code == 200

    # 1 undispatched subscription meal fills daily_capacity=1 for today -> hidden from discovery & blocked on quote/order
    disc_today = (
        await client.get(f"/customer/kitchens?lat=12.9784&lng=77.6408&service_date={today.isoformat()}")
    ).json()
    assert all(k["id"] != kitchen_id for k in disc_today)

    # Still discoverable for tomorrow (0 load tomorrow)
    disc_tomorrow = (
        await client.get(f"/customer/kitchens?lat=12.9784&lng=77.6408&service_date={tomorrow.isoformat()}")
    ).json()
    assert any(k["id"] == kitchen_id for k in disc_tomorrow)

    order_payload = {
        "kitchen_id": kitchen_id,
        "address_id": addr_id,
        "items": [{"menu_item_id": item_id, "quantity": 1}],
    }
    assert (await client.post("/orders/quote", headers=cust_h, json=order_payload)).status_code == 400
    assert (await client.post("/orders", headers=cust_h, json=order_payload)).status_code == 400

    # Bump daily_capacity=2 and dispatch the subscription meal (fulfilment now has order_id set)
    assert (await client.patch("/kitchen/ops", headers=kit_h, json={"daily_capacity": 2})).status_code == 200
    fid = sub["fulfilments"][0]["id"]
    disp = await client.post(f"/subscriptions/fulfilments/{fid}/dispatch", headers=kit_h)
    assert disp.status_code == 201

    # Load is 1 (the materialized order, NOT 2) -> 1 regular order succeeds, 2nd regular order is blocked
    o1 = await client.post("/orders", headers=cust_h, json=order_payload)
    assert o1.status_code == 201
    o2 = await client.post("/orders", headers=cust_h, json=order_payload)
    assert o2.status_code == 400


async def test_subscription_plan_edit_and_soft_deactivate(client, seed_base):
    """FR-052: Kitchen can edit plan fields (with validation & null guards) and deactivate without breaking existing subscribers."""
    cust_h, kit_h = seed_base["cust_h"], seed_base["kit_h"]
    addr_id = str(seed_base["address"].id)

    plan = (
        await client.post(
            "/subscriptions/plans",
            headers=kit_h,
            json={
                "title": "Original Daily Lunch",
                "description": "Simple homestyle thali",
                "plan_type": "daily",
                "slots": ["Lunch"],
                "eligible_days": list(WEEKDAY_NAMES),
                "duration_days": 1,
                "price": "160.00",
                "per_meal_price": "160.00",
                "capacity": 5,
            },
        )
    ).json()
    plan_id = plan["id"]

    # Explicit null on non-nullable field -> 422
    assert (
        await client.patch(f"/subscriptions/plans/{plan_id}", headers=kit_h, json={"title": None})
    ).status_code == 422

    # Slot not configured on kitchen -> 422
    assert (
        await client.patch(
            f"/subscriptions/plans/{plan_id}", headers=kit_h, json={"slots": ["Brunch 11:00 AM"]}
        )
    ).status_code == 422

    # Valid edit updates fields cleanly
    edited = await client.patch(
        f"/subscriptions/plans/{plan_id}",
        headers=kit_h,
        json={"title": "Updated Homestyle Lunch", "price": "175.00", "per_meal_price": "175.00", "capacity": 12},
    )
    assert edited.status_code == 200
    body = edited.json()
    assert body["title"] == "Updated Homestyle Lunch"
    assert Decimal(body["price"]) == Decimal("175.00")
    assert body["capacity"] == 12

    # Existing customer subscribes before deactivation
    sub = (
        await client.post(
            "/subscriptions",
            headers=cust_h,
            json={
                "plan_id": plan_id,
                "address_id": addr_id,
                "payment_option": "full_plan",
                "start_date": ist_today().isoformat(),
            },
        )
    ).json()
    raw, h = sign_upi_webhook(
        {"provider_reference": sub["payment_reference"], "status": "succeeded", "amount": "175.00"}
    )
    assert (await client.post("/webhooks/upi", content=raw, headers=h)).status_code == 200

    # Soft-deactivate plan -> hidden from public listing & new signups blocked (404)
    assert (await client.delete(f"/subscriptions/plans/{plan_id}", headers=kit_h)).status_code == 204
    assert all(p["id"] != plan_id for p in (await client.get("/subscriptions/plans")).json())
    assert (
        await client.post(
            "/subscriptions",
            headers=cust_h,
            json={"plan_id": plan_id, "address_id": addr_id, "payment_option": "full_plan"},
        )
    ).status_code == 404

    # Existing active subscriber's meal can still be dispatched normally
    fid = sub["fulfilments"][0]["id"]
    assert (await client.post(f"/subscriptions/fulfilments/{fid}/dispatch", headers=kit_h)).status_code == 201


async def test_upcoming_meal_reminders_deduplicate_and_respect_preferences(client, seed_base, fake_arq):
    """FR-056: Reminders fire once inside the IST slot lead window and honor subscription_reminders opt-out."""
    cust_h, kit_h = seed_base["cust_h"], seed_base["kit_h"]
    addr_id = str(seed_base["address"].id)
    today = ist_today()

    plan = (
        await client.post(
            "/subscriptions/plans",
            headers=kit_h,
            json={
                "title": "Reminder Lunch Plan",
                "plan_type": "daily",
                "slots": ["Lunch"],
                "eligible_days": list(WEEKDAY_NAMES),
                "duration_days": 1,
                "price": "150.00",
                "per_meal_price": "150.00",
            },
        )
    ).json()

    # 1. Active per_meal subscription (unpaid) -> reminder prompts customer to complete payment
    sub = (
        await client.post(
            "/subscriptions",
            headers=cust_h,
            json={
                "plan_id": plan["id"],
                "address_id": addr_id,
                "payment_option": "per_meal",
                "start_date": today.isoformat(),
            },
        )
    ).json()
    fid = sub["fulfilments"][0]["id"]

    too_early = datetime.combine(today, time(9, 0), tzinfo=IST)
    in_window = datetime.combine(today, time(11, 45), tzinfo=IST)

    assert await send_upcoming_meal_reminders({"redis": fake_arq}, now_ist=too_early) == 0
    assert await send_upcoming_meal_reminders({"redis": fake_arq}, now_ist=in_window) == 1
    # Calling again in the same window is deduplicated (0 duplicates)
    assert await send_upcoming_meal_reminders({"redis": fake_arq}, now_ist=in_window) == 0

    await fake_arq.run_immediate()
    notifs = (await client.get("/notifications", headers=cust_h)).json()
    reminder = next(n for n in notifs if n["entity_type"] == "subscription_reminder" and n["entity_id"] == fid)
    assert reminder["delivery_status"] == "sent"
    assert "Complete payment" in reminder["body"]

    # 2. Customer opts out of subscription_reminders -> reminder stays in inbox with delivery_status=skipped
    assert (await client.patch("/auth/me", headers=cust_h, json={"subscription_reminders": False})).status_code == 200
    sub2 = (
        await client.post(
            "/subscriptions",
            headers=cust_h,
            json={
                "plan_id": plan["id"],
                "address_id": addr_id,
                "payment_option": "full_plan",
                "start_date": today.isoformat(),
            },
        )
    ).json()
    raw, h = sign_upi_webhook(
        {"provider_reference": sub2["payment_reference"], "status": "succeeded", "amount": "150.00"}
    )
    await client.post("/webhooks/upi", content=raw, headers=h)
    fid2 = sub2["fulfilments"][0]["id"]

    assert await send_upcoming_meal_reminders({"redis": fake_arq}, now_ist=in_window) == 1
    notifs2 = (await client.get("/notifications", headers=cust_h)).json()
    reminder2 = next(n for n in notifs2 if n["entity_type"] == "subscription_reminder" and n["entity_id"] == fid2)
    assert reminder2["push_eligible"] is False
    assert reminder2["delivery_status"] == "skipped"


async def test_live_rider_location_ping_and_order_tracking_eta(client, seed_base):
    """FR-063: Rider GPS ping updates live tracking & ETA during active delivery and hides coordinates once delivered."""
    cust_h, kit_h, dp_h = seed_base["cust_h"], seed_base["kit_h"], seed_base["dp_h"]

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
    order_id = order["id"]

    # Kitchen role cannot access rider tracking (403)
    assert (await client.get(f"/orders/{order_id}/tracking", headers=kit_h)).status_code == 403

    # Before partner assignment, tracking is inactive
    t0 = (await client.get(f"/orders/{order_id}/tracking", headers=cust_h)).json()
    assert t0["tracking_active"] is False and t0["rider_lat"] is None and t0["eta_mins"] is None

    # Advance order to partner_assigned
    ref = (
        await client.post(f"/orders/{order_id}/payment/select", headers=cust_h, json={"method": "upi"})
    ).json()["provider_reference"]
    raw, h = sign_upi_webhook({"provider_reference": ref, "status": "succeeded", "amount": order["total_amount"]})
    await client.post("/webhooks/upi", content=raw, headers=h)
    await client.post(f"/orders/{order_id}/kitchen/accept", headers=kit_h)
    await client.post(f"/orders/{order_id}/kitchen/prepare", headers=kit_h)
    await client.post(f"/orders/{order_id}/kitchen/ready", headers=kit_h)
    offer = (await client.get("/delivery/offers", headers=dp_h)).json()[0]
    await client.post(f"/delivery/offers/{offer['id']}/accept", headers=dp_h)

    # Rider pings live location en route to kitchen
    ping1 = await client.post(
        "/delivery/location",
        headers=dp_h,
        params={"current_lat": "12.972000", "current_lng": "77.635000"},
    )
    assert ping1.status_code == 200

    t_assigned = (await client.get(f"/orders/{order_id}/tracking", headers=cust_h)).json()
    assert t_assigned["tracking_active"] is True
    assert Decimal(t_assigned["rider_lat"]) == Decimal("12.972000")
    assert Decimal(t_assigned["rider_lng"]) == Decimal("77.635000")
    assert t_assigned["eta_mins"] >= 5
    assert t_assigned["routing_provider"] == "haversine"

    # Rider picks up and pings updated location en route to customer
    await client.post(f"/delivery/orders/{order_id}/pickup", headers=dp_h)
    ping2 = await client.post(
        "/delivery/location",
        headers=dp_h,
        params={"current_lat": "12.977500", "current_lng": "77.640000"},
    )
    assert ping2.status_code == 200

    t_picked = (await client.get(f"/orders/{order_id}/tracking", headers=cust_h)).json()
    assert t_picked["tracking_active"] is True
    assert Decimal(t_picked["rider_lat"]) == Decimal("12.977500")
    assert Decimal(t_picked["distance_remaining_km"]) < Decimal(t_assigned["distance_remaining_km"])

    # Once delivered, tracking deactivates and rider coordinates are no longer exposed
    await client.post(f"/delivery/orders/{order_id}/complete", headers=dp_h)
    t_done = (await client.get(f"/orders/{order_id}/tracking", headers=cust_h)).json()
    assert t_done["tracking_active"] is False and t_done["rider_lat"] is None