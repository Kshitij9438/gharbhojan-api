from decimal import Decimal

from tests.conftest import sign_upi_webhook


async def test_auth_suspended_login_dup_email_doc_guard_and_409_uniques(client, seed_base, fake_arq):
    adm_h, cust_h, kit_h, dp_h = (
        seed_base["admin_h"],
        seed_base["cust_h"],
        seed_base["kit_h"],
        seed_base["dp_h"],
    )

    # 1. Duplicate email on /auth/register returns 409 (not 500)
    r_dup_email = await client.post(
        "/auth/register",
        json={
            "full_name": "Dup Email User",
            "phone": "9999900001",
            "email": seed_base["customer"].email,
            "password": "Password123!",
            "role": "customer",
        },
    )
    assert r_dup_email.status_code == 409

    # 2. Suspended user cannot obtain a new JWT from /auth/login (403)
    await client.patch(
        f"/admin/users/{seed_base['customer'].id}/status",
        headers=adm_h,
        json={"status": "suspended", "reason": "Abuse check"},
    )
    r_susp_login = await client.post(
        "/auth/login",
        json={"phone": seed_base["customer"].phone, "password": "Customer123!"},
    )
    assert r_susp_login.status_code == 403

    # Reactivate customer for subsequent checks
    await client.patch(
        f"/admin/users/{seed_base['customer'].id}/status",
        headers=adm_h,
        json={"status": "active", "reason": "Cleared"},
    )

    # 3. Uploading a valid document to an already-approved kitchen application returns 409
    r_doc_approved = await client.post(
        "/kitchen/application/documents",
        headers=kit_h,
        json={"doc_type": "kitchen_photo", "file_key": "docs/extra.jpg"},
    )
    assert r_doc_approved.status_code == 409

    # 4. Duplicate (city, name) locality returns 409 (not 500)
    r_dup_loc = await client.post(
        "/admin/localities",
        headers=adm_h,
        json={
            "city": "Bengaluru",
            "name": "Indiranagar",
            "center_lat": "12.978400",
            "center_lng": "77.640800",
        },
    )
    assert r_dup_loc.status_code == 409

    # 5. Complete two orders -> duplicate payout provider_reference returns 409 (not 500)
    async def _deliver_one_order() -> None:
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
        ref = (
            await client.post(f"/orders/{o['id']}/payment/select", headers=cust_h, json={"method": "upi"})
        ).json()["provider_reference"]
        raw, h = sign_upi_webhook({"provider_reference": ref, "status": "succeeded", "amount": o["total_amount"]})
        await client.post("/webhooks/upi", content=raw, headers=h)
        await client.post(f"/orders/{o['id']}/kitchen/prepare", headers=kit_h)
        await client.post(f"/orders/{o['id']}/kitchen/ready", headers=kit_h)
        assert any(j["func"] == "expire_delivery_offer" for j in fake_arq.jobs)
        offer = (await client.get("/delivery/offers", headers=dp_h)).json()[0]
        await client.post(f"/delivery/offers/{offer['id']}/accept", headers=dp_h)
        await client.post(f"/delivery/orders/{o['id']}/pickup", headers=dp_h)
        await client.post(f"/delivery/orders/{o['id']}/complete", headers=dp_h)

    await _deliver_one_order()
    s1 = await client.post(
        "/ledger/admin/settle-payout",
        headers=adm_h,
        json={"kitchen_id": str(seed_base["kitchen"].id), "provider_reference": "PAYOUT_DUP_001"},
    )
    assert s1.status_code == 201 and Decimal(s1.json()["amount"]) > Decimal("0.00")

    await _deliver_one_order()
    s2 = await client.post(
        "/ledger/admin/settle-payout",
        headers=adm_h,
        json={"kitchen_id": str(seed_base["kitchen"].id), "provider_reference": "PAYOUT_DUP_001"},
    )
    assert s2.status_code == 409