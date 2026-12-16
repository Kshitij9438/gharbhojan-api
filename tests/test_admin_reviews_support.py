from datetime import timedelta
from decimal import Decimal

from app.domain.geo import ist_today
from tests.conftest import sign_upi_webhook


async def test_admin_onboarding_guards_doc_review_config_and_users(client, seed_base, fake_arq):
    adm_h = seed_base["admin_h"]
    locality_id = str(seed_base["locality"].id)

    # Register fresh kitchen owner & create draft application
    reg = (
        await client.post(
            "/auth/register",
            json={"full_name": "New Chef", "phone": "9111122222", "password": "Password123!", "role": "kitchen"},
        )
    ).json()
    new_kit_h = {"Authorization": f"Bearer {reg['access_token']}"}

    draft = (
        await client.post(
            "/kitchen/application",
            headers=new_kit_h,
            json={
                "locality_id": locality_id,
                "name": "Chef Draft Kitchen",
                "cuisines": ["North Indian"],
                "address": "10, 5th Cross, Indiranagar",
                "area": "Indiranagar",
                "city": "Bengaluru",
                "latitude": "12.976000",
                "longitude": "77.639000",
                "fssai_number": "DEMO-FSSAI-11112222",
                "fssai_category": "Registration",
            },
        )
    ).json()

    # Approving DRAFT or reinstating unapproved kitchen blocked
    assert (
        await client.post(
            f"/admin/kitchen-applications/{draft['id']}/decision",
            headers=adm_h,
            json={"status": "approved", "reason": "Bypass"},
        )
    ).status_code == 409
    assert (
        await client.post(
            f"/admin/kitchens/{draft['kitchen_id']}/suspend?is_active=true&reason=Premature",
            headers=adm_h,
        )
    ).status_code == 409

    # Attach 4 docs (with required valid_until on fssai_licence), submit, reject one doc -> blocked (422)
    next_year = (ist_today() + timedelta(days=365)).isoformat()
    doc_ids = {}
    for dt in ("identity_proof", "address_proof", "fssai_licence", "kitchen_photo"):
        payload = {"doc_type": dt, "file_key": f"docs/{dt}.jpg"}
        if dt == "fssai_licence":
            payload["valid_until"] = next_year
        doc = (
            await client.post(
                "/kitchen/application/documents",
                headers=new_kit_h,
                json=payload,
            )
        ).json()
        doc_ids[dt] = doc["id"]

    await client.post("/kitchen/application/submit", headers=new_kit_h)
    viewed = await client.get(f"/admin/kitchen-applications/{draft['id']}/documents", headers=adm_h)
    assert viewed.status_code == 200 and len(viewed.json()) == 4

    await client.post(
        f"/admin/documents/{doc_ids['fssai_licence']}/review",
        headers=adm_h,
        json={"status": "rejected", "reason": "Blurry scan"},
    )
    assert (
        await client.post(
            f"/admin/kitchen-applications/{draft['id']}/decision",
            headers=adm_h,
            json={"status": "approved", "reason": "Should fail with rejected doc"},
        )
    ).status_code == 422

    # Verify FSSAI -> still blocked (422) while other 3 docs remain pending
    await client.post(
        f"/admin/documents/{doc_ids['fssai_licence']}/review",
        headers=adm_h,
        json={"status": "verified", "reason": "Clear scan confirmed"},
    )
    assert (
        await client.post(
            f"/admin/kitchen-applications/{draft['id']}/decision",
            headers=adm_h,
            json={"status": "approved", "reason": "Should fail while docs are still pending"},
        )
    ).status_code == 422

    # Verify remaining 3 docs -> approval succeeds and syncs fssai_valid_until onto kitchen
    for dt in ("identity_proof", "address_proof", "kitchen_photo"):
        await client.post(
            f"/admin/documents/{doc_ids[dt]}/review",
            headers=adm_h,
            json={"status": "verified", "reason": f"{dt} verified"},
        )
    approved = await client.post(
        f"/admin/kitchen-applications/{draft['id']}/decision",
        headers=adm_h,
        json={"status": "approved", "reason": "All checks passed"},
    )
    assert approved.status_code == 200 and approved.json()["status"] == "approved"

    # Admin config, dashboard & user provisioning + suspension
    cfg_r = await client.patch(
        "/admin/config",
        headers=adm_h,
        json={"delivery_base_payout": "42.00", "reason": "Test payout bump"},
    )
    assert cfg_r.status_code == 200 and Decimal(cfg_r.json()["delivery_base_payout"]) == Decimal("42.00")
    assert (await client.get("/admin/dashboard", headers=adm_h)).status_code == 200

    prov = await client.post(
        "/admin/users",
        headers=adm_h,
        json={
            "role": "delivery",
            "full_name": "Rohan Rider",
            "phone": "9222233333",
            "password": "Password123!",
            "vehicle_type": "Bike",
            "vehicle_number": "KA-01-AA-9999",
        },
    )
    assert prov.status_code == 201
    rider_tok = (
        await client.post("/auth/login", json={"phone": "9222233333", "password": "Password123!"})
    ).json()["access_token"]
    rider_h = {"Authorization": f"Bearer {rider_tok}"}
    assert (await client.get("/auth/me", headers=rider_h)).status_code == 200

    susp = await client.patch(
        f"/admin/users/{prov.json()['id']}/status",
        headers=adm_h,
        json={"status": "suspended", "reason": "Test suspension"},
    )
    assert susp.status_code == 200 and susp.json()["status"] == "suspended"
    assert (await client.get("/auth/me", headers=rider_h)).status_code == 401


async def test_kitchen_crud_discovery_reviews_support_and_notifications(client, seed_base, fake_arq):
    cust_h, kit_h, dp_h, sup_h = (
        seed_base["cust_h"],
        seed_base["kit_h"],
        seed_base["dp_h"],
        seed_base["support_h"],
    )
    kitchen_id = str(seed_base["kitchen"].id)

    # Kitchen profile + menu CRUD + dish search
    assert (await client.patch("/kitchen/profile", headers=kit_h, json={"specialty": "Ghee Pongal & Coffee"})).status_code == 200
    new_item = (
        await client.post(
            "/kitchen/menu",
            headers=kit_h,
            json={"name": "Filter Coffee Flask", "price": "90.00", "category": "Beverages", "cuisine": "South Indian"},
        )
    ).json()
    edited = await client.patch(f"/kitchen/menu/{new_item['id']}", headers=kit_h, json={"price": "80.00"})
    assert edited.status_code == 200 and Decimal(edited.json()["price"]) == Decimal("80.00")

    found = (await client.get("/customer/kitchens?lat=12.9784&lng=77.6408&q=Filter+Coffee&max_price=85&veg_only=true")).json()
    assert len(found) == 1 and found[0]["id"] == kitchen_id

    assert (await client.delete(f"/kitchen/menu/{new_item['id']}", headers=kit_h)).status_code == 204
    assert (await client.get("/customer/kitchens?lat=12.9784&lng=77.6408&q=Filter+Coffee")).json() == []

    # Complete an order -> review gated before delivery, allowed once after delivery
    order = (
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
    assert (
        await client.post("/reviews", headers=cust_h, json={"order_id": order["id"], "rating": 5, "comment": "Too early"})
    ).status_code == 403

    await client.post(f"/orders/{order['id']}/kitchen/accept", headers=kit_h)
    ref = (await client.post(f"/orders/{order['id']}/payment/select", headers=cust_h, json={"method": "upi"})).json()["provider_reference"]
    raw, h = sign_upi_webhook({"provider_reference": ref, "status": "succeeded", "amount": order["total_amount"]})
    await client.post("/webhooks/upi", content=raw, headers=h)
    await client.post(f"/orders/{order['id']}/kitchen/prepare", headers=kit_h)
    await client.post(f"/orders/{order['id']}/kitchen/ready", headers=kit_h)
    offer = (await client.get("/delivery/offers", headers=dp_h)).json()[0]
    await client.post(f"/delivery/offers/{offer['id']}/accept", headers=dp_h)
    await client.post(f"/delivery/orders/{order['id']}/pickup", headers=dp_h)
    await client.post(f"/delivery/orders/{order['id']}/complete", headers=dp_h)

    assert (
        await client.post("/reviews", headers=cust_h, json={"order_id": order["id"], "rating": 5, "comment": "Delicious!"})
    ).status_code == 201
    assert (
        await client.post("/reviews", headers=cust_h, json={"order_id": order["id"], "rating": 4, "comment": "Duplicate"})
    ).status_code == 409

    # Support ownership check, public vs internal notes, audited search
    other = (
        await client.post(
            "/auth/register",
            json={"full_name": "Other User", "phone": "9333344444", "password": "Password123!", "role": "customer"},
        )
    ).json()
    other_h = {"Authorization": f"Bearer {other['access_token']}"}
    assert (
        await client.post(
            "/support/tickets",
            headers=other_h,
            json={"category": "order_problem", "order_id": order["id"], "subject": "Spoof", "description": "Not my order"},
        )
    ).status_code == 403

    tkt = (
        await client.post(
            "/support/tickets",
            headers=cust_h,
            json={"category": "order_problem", "order_id": order["id"], "subject": "Lid loose", "description": "Minor spill"},
        )
    ).json()
    await client.post(f"/support/tickets/{tkt['id']}/notes", headers=sup_h, json={"body": "Internal note", "is_internal": True})
    await client.post(f"/support/tickets/{tkt['id']}/notes", headers=sup_h, json={"body": "Public reply", "is_internal": False})

    assert len((await client.get(f"/support/tickets/{tkt['id']}", headers=cust_h)).json()["notes"]) == 1
    assert len((await client.get(f"/support/tickets/{tkt['id']}", headers=sup_h)).json()["notes"]) == 2

    search = await client.get(f"/support/search?phone=9845023190&order_code={order['order_code']}", headers=sup_h)
    assert search.status_code == 200 and len(search.json()["orders"]) == 1

    # Notifications delivered via worker & marked read
    await fake_arq.run_immediate()
    notifs = (await client.get("/notifications?unread_only=true", headers=cust_h)).json()
    assert len(notifs) >= 1 and notifs[0]["push_delivered_at"] is not None
    assert (await client.post(f"/notifications/{notifs[0]['id']}/read", headers=cust_h)).json()["is_read"] is True