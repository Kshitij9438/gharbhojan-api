from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

from sqlalchemy import select, text

from app.domain.geo import ist_today
from app.domain.notifications import create_notification
from app.models import CustomerSubscription, NotificationCategory
from app.workers.tasks import expire_unpaid_subscription
from tests.conftest import sign_upi_webhook


async def test_per_meal_subscription_requires_payment_and_credits_on_delivery(client, seed_base, fake_arq):
    cust_h, kit_h, dp_h = seed_base["cust_h"], seed_base["kit_h"], seed_base["dp_h"]
    addr_id = str(seed_base["address"].id)

    plan = (
        await client.post(
            "/subscriptions/plans",
            headers=kit_h,
            json={
                "title": "Per-Meal Daily Lunch",
                "plan_type": "daily",
                "slots": ["Lunch"],
                "eligible_days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
                "duration_days": 1,
                "price": "150.00",
                "per_meal_price": "150.00",
            },
        )
    ).json()

    # Subscribe starting TODAY so the meal can be dispatched today
    sub = (
        await client.post(
            "/subscriptions",
            headers=cust_h,
            json={
                "plan_id": plan["id"],
                "address_id": addr_id,
                "payment_option": "per_meal",
                "start_date": ist_today().isoformat(),
            },
        )
    ).json()
    fulfilment_id = sub["fulfilments"][0]["id"]
    assert sub["fulfilments"][0]["payment_status"] == "unselected"

    # Kitchen CANNOT dispatch an unpaid per-meal fulfilment
    r_unpaid = await client.post(f"/subscriptions/fulfilments/{fulfilment_id}/dispatch", headers=kit_h)
    assert r_unpaid.status_code == 409

    # Customer initiates UPI for the fulfilment -> webhook verifies -> kitchen dispatches real delivery order
    pay_r = await client.post(
        f"/subscriptions/{sub['id']}/fulfilments/{fulfilment_id}/pay",
        headers=cust_h,
        json={"method": "upi"},
    )
    assert pay_r.status_code == 200
    ref = pay_r.json()["provider_reference"]
    assert ref.startswith("UPI_MEAL_")

    raw, h = sign_upi_webhook({"provider_reference": ref, "status": "succeeded", "amount": "150.00"})
    wh = await client.post("/webhooks/upi", content=raw, headers=h)
    assert wh.status_code == 200 and wh.json()["payment_status"] == "paid"

    disp = await client.post(f"/subscriptions/fulfilments/{fulfilment_id}/dispatch", headers=kit_h)
    assert disp.status_code == 201
    order_id = disp.json()["id"]

    # Kitchen prepares -> ready -> delivery partner picks up & completes -> fulfilment delivered & ledger credited
    await client.post(f"/orders/{order_id}/kitchen/prepare", headers=kit_h)
    await client.post(f"/orders/{order_id}/kitchen/ready", headers=kit_h)
    offer = (await client.get("/delivery/offers", headers=dp_h)).json()[0]
    await client.post(f"/delivery/offers/{offer['id']}/accept", headers=dp_h)
    await client.post(f"/delivery/orders/{order_id}/pickup", headers=dp_h)
    await client.post(f"/delivery/orders/{order_id}/complete", headers=dp_h)

    mine = (await client.get("/subscriptions/mine", headers=cust_h)).json()
    assert mine[0]["served_meals"] == 1
    assert mine[0]["fulfilments"][0]["status"] == "delivered"

    # Kitchen ledger credited 150 - 12% = 132.00
    ledger = (await client.get("/ledger/kitchen/me", headers=kit_h)).json()
    assert Decimal(ledger["pending_payable_balance"]) == Decimal("132.00")


async def test_pending_subscription_expiry_frees_capacity_and_retry_works(client, seed_base, db_session, fake_arq):
    cust_h, kit_h = seed_base["cust_h"], seed_base["kit_h"]
    addr_id = str(seed_base["address"].id)

    plan = (
        await client.post(
            "/subscriptions/plans",
            headers=kit_h,
            json={
                "title": "Single Slot Plan",
                "plan_type": "daily",
                "slots": ["Lunch"],
                "eligible_days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
                "duration_days": 1,
                "price": "140.00",
                "per_meal_price": "140.00",
                "capacity": 1,
            },
        )
    ).json()

    sub1 = (
        await client.post(
            "/subscriptions",
            headers=cust_h,
            json={"plan_id": plan["id"], "address_id": addr_id, "payment_option": "full_plan"},
        )
    ).json()
    assert sub1["status"] == "pending_payment" and sub1["payment_deadline_at"] is not None

    mine = (await client.get("/subscriptions/mine", headers=cust_h)).json()
    assert mine[0]["payment_reference"] == sub1["payment_reference"]

    retried = (await client.post(f"/subscriptions/{sub1['id']}/payment/retry", headers=cust_h)).json()
    assert retried["payment_reference"] != sub1["payment_reference"]

    blocked = await client.post(
        "/subscriptions",
        headers=cust_h,
        json={"plan_id": plan["id"], "address_id": addr_id, "payment_option": "full_plan"},
    )
    assert blocked.status_code == 409

    sub_row = (
        await db_session.execute(select(CustomerSubscription).where(CustomerSubscription.id == uuid.UUID(sub1["id"])))
    ).scalar_one()
    sub_row.payment_deadline_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    await db_session.commit()

    assert await expire_unpaid_subscription({"redis": fake_arq}, sub1["id"]) == "expired"

    sub2 = await client.post(
        "/subscriptions",
        headers=cust_h,
        json={"plan_id": plan["id"], "address_id": addr_id, "payment_option": "full_plan"},
    )
    assert sub2.status_code == 201


async def test_config_delivery_payout_partner_offer_alert_and_push_tracking(client, seed_base, db_session, fake_arq):
    adm_h, cust_h, kit_h, dp_h = (
        seed_base["admin_h"],
        seed_base["cust_h"],
        seed_base["kit_h"],
        seed_base["dp_h"],
    )

    await client.patch(
        "/admin/config",
        headers=adm_h,
        json={"delivery_base_payout": "50.00", "delivery_per_km_payout": "10.00", "reason": "Test payout config"},
    )

    await client.patch("/auth/me", headers=kit_h, json={"notifications_enabled": False})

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

    owner_id = seed_base["owner"].id
    db_session.expire_all()
    opt_notif = await create_notification(
        db_session,
        user_id=owner_id,
        category=NotificationCategory.SYSTEM,
        title="Weekly Promo Tip",
        body="Optional marketing tip",
        is_transactional=False,
    )
    await db_session.commit()
    assert opt_notif.delivery_status.value == "skipped" and opt_notif.push_eligible is False

    await fake_arq.run_immediate()
    kit_notifs = (await client.get("/notifications", headers=kit_h)).json()
    order_notif = next(n for n in kit_notifs if n["entity_id"] == order["id"])
    assert order_notif["is_transactional"] is True
    assert order_notif["delivery_status"] == "sent"
    assert order_notif["provider_reference"].startswith("PUSH_DEV_")

    await client.post(f"/orders/{order['id']}/kitchen/accept", headers=kit_h)
    ref = (await client.post(f"/orders/{order['id']}/payment/select", headers=cust_h, json={"method": "upi"})).json()["provider_reference"]
    raw, h = sign_upi_webhook({"provider_reference": ref, "status": "succeeded", "amount": order["total_amount"]})
    await client.post("/webhooks/upi", content=raw, headers=h)
    await client.post(f"/orders/{order['id']}/kitchen/prepare", headers=kit_h)
    await client.post(f"/orders/{order['id']}/kitchen/ready", headers=kit_h)

    offers = (await client.get("/delivery/offers", headers=dp_h)).json()
    expected_payout = (Decimal("50.00") + Decimal(order["distance_km"]) * Decimal("10.00")).quantize(Decimal("0.01"))
    assert Decimal(offers[0]["payout_amount"]) == expected_payout

    await fake_arq.run_immediate()
    dp_notifs = (await client.get("/notifications", headers=dp_h)).json()
    assert any(n["entity_type"] == "delivery_offer" and n["delivery_status"] == "sent" for n in dp_notifs)

    no_dev = (
        await client.post(
            "/auth/register",
            json={"full_name": "No Device User", "phone": "9444455555", "password": "Password123!", "role": "customer"},
        )
    ).json()
    no_dev_h = {"Authorization": f"Bearer {no_dev['access_token']}"}
    n_fail = await create_notification(
        db_session,
        user_id=uuid.UUID(no_dev["user"]["id"]),
        category=NotificationCategory.ORDER,
        title="Test Fail",
        body="No registered device",
        is_transactional=True,
    )
    await db_session.commit()
    await fake_arq.enqueue_job("deliver_push_notification", str(n_fail.id))
    await fake_arq.run_immediate()
    no_dev_notifs = (await client.get("/notifications", headers=no_dev_h)).json()
    assert no_dev_notifs[0]["delivery_status"] == "failed"
    assert no_dev_notifs[0]["failure_reason"] is not None


async def test_alembic_check_constraints_present(db_session):
    """Verify Alembic migration actually created both XOR check constraints in PostgreSQL."""
    rows = (
        await db_session.execute(
            text(
                "SELECT conname FROM pg_constraint "
                "WHERE conname IN ('ck_payment_exactly_one_target', 'ck_refund_exactly_one_target')"
            )
        )
    ).scalars().all()
    assert set(rows) == {"ck_payment_exactly_one_target", "ck_refund_exactly_one_target"}