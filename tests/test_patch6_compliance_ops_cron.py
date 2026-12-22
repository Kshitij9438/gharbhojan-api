import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select

from app.core.security import hash_password
from app.domain.geo import ist_today
from app.models import (
    CustomerSubscription,
    Kitchen,
    KitchenApplicationStatus,
    Order,
    OrderStatus,
    SubscriptionStatus,
    User,
    UserRole,
)
from app.workers.tasks import sweep_overdue_timers
from tests.conftest import sign_upi_webhook


async def test_document_leak_closed_and_fssai_expiry_enforced(client, seed_base, db_session):
    adm_h, cust_h = seed_base["admin_h"], seed_base["cust_h"]
    locality_id = str(seed_base["locality"].id)

    # Register kitchen with EXPIRED FSSAI licence
    reg = (
        await client.post(
            "/auth/register",
            json={"full_name": "Expired FSSAI Chef", "phone": "9555511111", "password": "Password123!", "role": "kitchen"},
        )
    ).json()
    exp_kit_h = {"Authorization": f"Bearer {reg['access_token']}"}
    yesterday = (ist_today() - timedelta(days=1)).isoformat()

    draft = (
        await client.post(
            "/kitchen/application",
            headers=exp_kit_h,
            json={
                "locality_id": locality_id,
                "name": "Expired Licence Kitchen",
                "cuisines": ["North Indian"],
                "address": "5, 2nd Cross, Indiranagar",
                "area": "Indiranagar",
                "city": "Bengaluru",
                "latitude": "12.976000",
                "longitude": "77.639000",
                "fssai_number": "DEMO-EXPIRED-001",
                "fssai_category": "Registration",
                "fssai_valid_until": yesterday,
            },
        )
    ).json()

    doc_ids = []
    for dt in ("identity_proof", "address_proof", "fssai_licence", "kitchen_photo"):
        payload = {"doc_type": dt, "file_key": f"secret/{dt}.jpg", "document_number": f"NUM-{dt}"}
        if dt == "fssai_licence":
            payload["valid_until"] = yesterday
        doc = (
            await client.post(
                "/kitchen/application/documents",
                headers=exp_kit_h,
                json=payload,
            )
        ).json()
        doc_ids.append(doc["id"])
    await client.post("/kitchen/application/submit", headers=exp_kit_h)

    # GET /admin/kitchen-applications MUST NOT expose file_key or document_number
    queue = (await client.get("/admin/kitchen-applications", headers=adm_h)).json()
    target_app = next(a for a in queue if a["application_id"] == draft["id"])
    assert len(target_app["documents"]) == 4
    assert all("file_key" not in d and "document_number" not in d for d in target_app["documents"])

    # Audited /documents view DOES expose file_key and writes an audit log
    full_docs = (await client.get(f"/admin/kitchen-applications/{draft['id']}/documents", headers=adm_h)).json()
    assert all("file_key" in d for d in full_docs)

    # Verify all 4 docs, then attempt approval -> blocked by expired FSSAI (422)
    for did in doc_ids:
        await client.post(
            f"/admin/documents/{did}/review",
            headers=adm_h,
            json={"status": "verified", "reason": "Doc checked"},
        )
    r_exp = await client.post(
        f"/admin/kitchen-applications/{draft['id']}/decision",
        headers=adm_h,
        json={"status": "approved", "reason": "Should fail due to expired FSSAI"},
    )
    assert r_exp.status_code == 422 and "expired FSSAI" in r_exp.text

    # Existing approved kitchen whose FSSAI expires -> hidden from discovery & blocked from ordering
    k = (await db_session.execute(select(Kitchen).where(Kitchen.id == seed_base["kitchen"].id))).scalar_one()
    k.fssai_valid_until = ist_today() - timedelta(days=1)
    await db_session.commit()

    assert (await client.get("/customer/kitchens?lat=12.9784&lng=77.6408")).json() == []
    assert (await client.get(f"/customer/kitchens/{k.id}/menu")).status_code == 404
    r_ord = await client.post(
        "/orders",
        headers=cust_h,
        json={
            "kitchen_id": str(k.id),
            "address_id": str(seed_base["address"].id),
            "items": [{"menu_item_id": str(seed_base["menu_item"].id), "quantity": 1}],
        },
    )
    assert r_ord.status_code == 400 and "FSSAI" in r_ord.text


async def test_owner_suspension_cascades_and_manual_assign_guards(client, seed_base, fake_arq):
    adm_h, cust_h, kit_h, dp_h = (
        seed_base["admin_h"],
        seed_base["cust_h"],
        seed_base["kit_h"],
        seed_base["dp_h"],
    )
    owner_id = str(seed_base["owner"].id)
    kitchen_id = str(seed_base["kitchen"].id)
    partner_id = str(seed_base["partner"].id)

    # Suspending kitchen owner cascades to kitchen (removed from discovery)
    susp = await client.patch(
        f"/admin/users/{owner_id}/status",
        headers=adm_h,
        json={"status": "suspended", "reason": "Compliance review"},
    )
    assert susp.status_code == 200
    assert (await client.get("/customer/kitchens?lat=12.9784&lng=77.6408")).json() == []

    # Cannot reinstate kitchen while owner account is suspended
    r_bad_re = await client.post(
        f"/admin/kitchens/{kitchen_id}/suspend?is_active=true&reason=Try+reinstate",
        headers=adm_h,
    )
    assert r_bad_re.status_code == 409

    # Reactivate owner -> reinstate kitchen -> open kitchen
    await client.patch(f"/admin/users/{owner_id}/status", headers=adm_h, json={"status": "active", "reason": "Cleared"})
    await client.post(f"/admin/kitchens/{kitchen_id}/suspend?is_active=true&reason=Cleared", headers=adm_h)
    await client.patch("/kitchen/ops", headers=kit_h, json={"is_open": True})

    # Place & prep an order while partner is OFFLINE -> manual assign must reject offline partner (409)
    await client.patch("/delivery/availability", headers=dp_h, json={"is_online": False})
    o = (
        await client.post(
            "/orders",
            headers=cust_h,
            json={
                "kitchen_id": kitchen_id,
                "address_id": str(seed_base["address"].id),
                "items": [{"menu_item_id": str(seed_base["menu_item"].id), "quantity": 1}],
            },
        )
    ).json()
    ref = (await client.post(f"/orders/{o['id']}/payment/select", headers=cust_h, json={"method": "upi"})).json()["provider_reference"]
    raw, h = sign_upi_webhook({"provider_reference": ref, "status": "succeeded", "amount": o["total_amount"]})
    await client.post("/webhooks/upi", content=raw, headers=h)
    await client.post(f"/orders/{o['id']}/kitchen/accept", headers=kit_h)
    await client.post(f"/orders/{o['id']}/kitchen/prepare", headers=kit_h)
    await client.post(f"/orders/{o['id']}/kitchen/ready", headers=kit_h)

    r_offline = await client.post(
        f"/operations/orders/{o['id']}/manual-assign-partner",
        headers=adm_h,
        json={"partner_user_id": partner_id, "reason": "Offline rider test"},
    )
    assert r_offline.status_code == 409

    # Partner comes online (auto-gets offer) -> manual assign succeeds & expires pending offer
    await client.patch("/delivery/availability", headers=dp_h, json={"is_online": True})
    r_assign = await client.post(
        f"/operations/orders/{o['id']}/manual-assign-partner",
        headers=adm_h,
        json={"partner_user_id": partner_id, "reason": "Manual override"},
    )
    assert r_assign.status_code == 200 and r_assign.json()["status"] == "partner_assigned"
    assert (await client.get("/delivery/offers", headers=dp_h)).json() == []

    # Support/Admin force-cancel releases partner and triggers full UPI refund
    fc = await client.post(
        f"/operations/orders/{o['id']}/force-cancel",
        headers=seed_base["support_h"],
        json={"reason": "Kitchen power outage reported", "issue_refund": True},
    )
    assert fc.status_code == 200 and fc.json()["refund_issued"] is True
    await fake_arq.run_immediate()
    refunds = (await client.get(f"/orders/{o['id']}/refunds", headers=cust_h)).json()
    assert refunds[0]["status"] == "completed"
    assert (await client.get("/delivery/active", headers=dp_h)).json() is None


async def test_penalty_reset_on_reinstate_capacity_hiding_and_support_audit(client, seed_base, db_session):
    adm_h, cust_h, kit_h, sup_h = (
        seed_base["admin_h"],
        seed_base["cust_h"],
        seed_base["kit_h"],
        seed_base["support_h"],
    )
    kitchen_id = str(seed_base["kitchen"].id)

    # Create a 2nd approved kitchen further away (1.5 km) so ranking changes are observable
    owner2 = User(
        role=UserRole.KITCHEN,
        full_name="Far Chef",
        phone="9666611111",
        password_hash=hash_password("Kitchen123!"),
    )
    db_session.add(owner2)
    await db_session.flush()
    kitchen2 = Kitchen(
        owner_id=owner2.id,
        locality_id=seed_base["locality"].id,
        name="Farther Clean Kitchen",
        cuisines=["South Indian"],
        address="100 Feet Road",
        area="Indiranagar",
        city="Bengaluru",
        latitude=Decimal("12.965000"),
        longitude=Decimal("77.640800"),
        application_status=KitchenApplicationStatus.APPROVED,
        is_active=True,
        is_open=True,
        operating_days=["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        operating_hours="12:00 AM - 11:59 PM",
        daily_capacity=20,
        fssai_valid_until=ist_today() + timedelta(days=365),
    )
    db_session.add(kitchen2)
    await db_session.commit()

    # Before incidents, closer Meenakshi kitchen is ranked #1 and flag is NOT leaked
    disc0 = (await client.get("/customer/kitchens?lat=12.9784&lng=77.6408")).json()
    assert disc0[0]["id"] == kitchen_id and "has_visibility_penalty" not in disc0[0]

    # Trigger 3 incidents -> auto-suspended; reinstate -> penalty_reset_at clears history!
    for i in range(3):
        o = (
            await client.post(
                "/orders",
                headers=cust_h,
                json={
                    "kitchen_id": kitchen_id,
                    "address_id": str(seed_base["address"].id),
                    "items": [{"menu_item_id": str(seed_base["menu_item"].id), "quantity": 1}],
                },
            )
        ).json()
        ref = (await client.post(f"/orders/{o['id']}/payment/select", headers=cust_h, json={"method": "upi"})).json()["provider_reference"]
        raw, h = sign_upi_webhook({"provider_reference": ref, "status": "succeeded", "amount": o["total_amount"]})
        await client.post("/webhooks/upi", content=raw, headers=h)
        await client.post(f"/orders/{o['id']}/kitchen/accept", headers=kit_h)
        await client.post(f"/orders/{o['id']}/kitchen/cancel", headers=kit_h, json={"reason": f"Cancel {i}"})
        if i == 1:
            disc_pen = (await client.get("/customer/kitchens?lat=12.9784&lng=77.6408")).json()
            assert disc_pen[0]["id"] == str(kitchen2.id) and disc_pen[1]["id"] == kitchen_id

    # Admin reinstates -> penalty_reset_at set -> next single incident starts fresh at WARNING
    await client.post(f"/admin/kitchens/{kitchen_id}/suspend?is_active=true&reason=Rehabilitated", headers=adm_h)
    await client.patch("/kitchen/ops", headers=kit_h, json={"is_open": True})

    disc_reset = (await client.get("/customer/kitchens?lat=12.9784&lng=77.6408")).json()
    assert disc_reset[0]["id"] == kitchen_id

    o_after = (
        await client.post(
            "/orders",
            headers=cust_h,
            json={
                "kitchen_id": kitchen_id,
                "address_id": str(seed_base["address"].id),
                "items": [{"menu_item_id": str(seed_base["menu_item"].id), "quantity": 1}],
            },
        )
    ).json()
    ref_after = (await client.post(f"/orders/{o_after['id']}/payment/select", headers=cust_h, json={"method": "upi"})).json()["provider_reference"]
    raw_after, h_after = sign_upi_webhook({"provider_reference": ref_after, "status": "succeeded", "amount": o_after["total_amount"]})
    await client.post("/webhooks/upi", content=raw_after, headers=h_after)
    await client.post(f"/orders/{o_after['id']}/kitchen/accept", headers=kit_h)
    await client.post(f"/orders/{o_after['id']}/kitchen/cancel", headers=kit_h, json={"reason": "Fresh incident"})
    latest_inc = (await client.get(f"/operations/kitchens/{kitchen_id}/incidents", headers=adm_h)).json()[0]
    assert latest_inc["action_taken"] == "warning"

    # FR-017: Kitchen at daily_capacity is hidden from discovery
    await client.patch("/kitchen/ops", headers=kit_h, json={"daily_capacity": 1})
    o_cap = (
        await client.post(
            "/orders",
            headers=cust_h,
            json={
                "kitchen_id": kitchen_id,
                "address_id": str(seed_base["address"].id),
                "items": [{"menu_item_id": str(seed_base["menu_item"].id), "quantity": 1}],
            },
        )
    ).json()
    disc_full = (await client.get("/customer/kitchens?lat=12.9784&lng=77.6408")).json()
    assert all(k["id"] != kitchen_id for k in disc_full)

    # FR-078 & FR-079: Support order view writes audit log + filtered dashboard works
    assert (await client.get(f"/orders/{o_cap['id']}", headers=sup_h)).status_code == 200
    logs = (await client.get("/admin/audit-logs?action=support.order_viewed", headers=adm_h)).json()
    assert any(log["target_id"] == o_cap["id"] for log in logs)

    today = ist_today().isoformat()
    dash = await client.get(
        f"/admin/dashboard?locality_id={seed_base['locality'].id}&date_from={today}&date_to={today}",
        headers=adm_h,
    )
    assert dash.status_code == 200 and dash.json()["orders_by_status"].get("payment_pending", 0) >= 1


async def test_cron_safety_net_sweeps_overdue_orders_and_subscriptions(client, seed_base, db_session, fake_arq):
    cust_h, kit_h = seed_base["cust_h"], seed_base["kit_h"]
    kitchen_id = str(seed_base["kitchen"].id)
    addr_id = str(seed_base["address"].id)
    item_id = str(seed_base["menu_item"].id)

    # 1. Overdue waiting_acceptance order (paid first, then awaiting kitchen acceptance)
    o1 = (
        await client.post(
            "/orders",
            headers=cust_h,
            json={"kitchen_id": kitchen_id, "address_id": addr_id, "items": [{"menu_item_id": item_id, "quantity": 1}]},
        )
    ).json()
    ref1 = (await client.post(f"/orders/{o1['id']}/payment/select", headers=cust_h, json={"method": "upi"})).json()["provider_reference"]
    raw1, h1 = sign_upi_webhook({"provider_reference": ref1, "status": "succeeded", "amount": o1["total_amount"]})
    await client.post("/webhooks/upi", content=raw1, headers=h1)

    # 2. Overdue payment_pending order (created directly in payment_pending)
    o2 = (
        await client.post(
            "/orders",
            headers=cust_h,
            json={"kitchen_id": kitchen_id, "address_id": addr_id, "items": [{"menu_item_id": item_id, "quantity": 1}]},
        )
    ).json()

    # 3. Overdue pending_payment subscription
    plan = (
        await client.post(
            "/subscriptions/plans",
            headers=kit_h,
            json={
                "title": "Sweep Test Plan",
                "plan_type": "daily",
                "slots": ["Lunch"],
                "eligible_days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
                "duration_days": 1,
                "price": "120.00",
                "per_meal_price": "120.00",
            },
        )
    ).json()
    sub = (
        await client.post(
            "/subscriptions",
            headers=cust_h,
            json={"plan_id": plan["id"], "address_id": addr_id, "payment_option": "full_plan"},
        )
    ).json()

    past = datetime.now(UTC) - timedelta(seconds=10)
    ord1 = (await db_session.execute(select(Order).where(Order.id == uuid.UUID(o1["id"])))).scalar_one()
    ord2 = (await db_session.execute(select(Order).where(Order.id == uuid.UUID(o2["id"])))).scalar_one()
    sub_row = (
        await db_session.execute(select(CustomerSubscription).where(CustomerSubscription.id == uuid.UUID(sub["id"])))
    ).scalar_one()
    ord1.acceptance_deadline_at = past
    ord2.payment_deadline_at = past
    sub_row.payment_deadline_at = past
    await db_session.commit()

    swept = await sweep_overdue_timers({"redis": fake_arq})
    assert swept["unaccepted_orders"] == 1
    assert swept["unpaid_orders"] == 1
    assert swept["unpaid_subscriptions"] == 1

    await fake_arq.run_immediate()
    o1_refunds = (await client.get(f"/orders/{o1['id']}/refunds", headers=cust_h)).json()
    assert len(o1_refunds) == 1 and o1_refunds[0]["status"] == "completed"

    assert (await client.get(f"/orders/{o1['id']}", headers=cust_h)).json()["status"] == OrderStatus.REJECTED.value
    assert (await client.get(f"/orders/{o2['id']}", headers=cust_h)).json()["status"] == OrderStatus.CANCELLED.value
    mine = (await client.get("/subscriptions/mine", headers=cust_h)).json()
    assert mine[0]["status"] == SubscriptionStatus.EXPIRED.value