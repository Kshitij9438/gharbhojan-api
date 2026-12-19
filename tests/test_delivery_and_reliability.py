
from tests.conftest import sign_upi_webhook


async def _make_ready_order(client, seed_base, payment_method: str = "upi") -> dict:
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
    sel = (
        await client.post(
            f"/orders/{order['id']}/payment/select",
            headers=cust_h,
            json={"method": payment_method},
        )
    ).json()
    if payment_method == "upi":
        raw, h = sign_upi_webhook(
            {"provider_reference": sel["provider_reference"], "status": "succeeded", "amount": order["total_amount"]}
        )
        await client.post("/webhooks/upi", content=raw, headers=h)
    await client.post(f"/orders/{order['id']}/kitchen/accept", headers=kit_h)
    await client.post(f"/orders/{order['id']}/kitchen/prepare", headers=kit_h)
    await client.post(f"/orders/{order['id']}/kitchen/ready", headers=kit_h)
    return order


async def test_offline_partner_auto_dispatch_offer_privacy_and_undeliverable_refund(client, seed_base, fake_arq):
    dp_h, sup_h, cust_h = seed_base["dp_h"], seed_base["support_h"], seed_base["cust_h"]

    # Partner offline while order becomes ready
    await client.patch("/delivery/availability", headers=dp_h, json={"is_online": False})
    order = await _make_ready_order(client, seed_base, "upi")
    assert (await client.get("/delivery/offers", headers=dp_h)).json() == []

    # Bug 9: Coming online auto-dispatches waiting order
    avail = (await client.patch("/delivery/availability", headers=dp_h, json={"is_online": True})).json()
    assert avail["dispatched_orders"] == 1

    offers = (await client.get("/delivery/offers", headers=dp_h)).json()
    assert len(offers) == 1
    # Bug 7: Offer must not expose street address before accept
    assert "delivery_address" not in offers[0]
    pre_order = (await client.get(f"/orders/{order['id']}", headers=dp_h)).json()
    assert "line1" not in pre_order["delivery_address_snapshot"]

    # Accept -> full address unlocked -> pickup -> undeliverable -> partner-fault refund
    await client.post(f"/delivery/offers/{offers[0]['id']}/accept", headers=dp_h)
    post_order = (await client.get(f"/orders/{order['id']}", headers=dp_h)).json()
    assert "line1" in post_order["delivery_address_snapshot"]

    await client.post(f"/delivery/orders/{order['id']}/pickup", headers=dp_h)
    await client.post(
        f"/delivery/orders/{order['id']}/undeliverable",
        headers=dp_h,
        json={"reason": "Container damaged in transit"},
    )

    attr = await client.post(
        f"/operations/orders/{order['id']}/attribute-undeliverable",
        headers=sup_h,
        json={"fault_attribution": "delivery_partner", "reason": "Spilled during ride"},
    )
    assert attr.status_code == 200 and attr.json()["refund_issued"] is True
    # Duplicate attribution blocked
    dup = await client.post(
        f"/operations/orders/{order['id']}/attribute-undeliverable",
        headers=sup_h,
        json={"fault_attribution": "delivery_partner", "reason": "Duplicate"},
    )
    assert dup.status_code == 409

    await fake_arq.run_immediate()
    refunds = (await client.get(f"/orders/{order['id']}/refunds", headers=cust_h)).json()
    assert refunds[0]["status"] == "completed"


async def test_kitchen_reliability_escalation_and_visibility_penalty(client, seed_base, fake_arq):
    cust_h, kit_h, adm_h = seed_base["cust_h"], seed_base["kit_h"], seed_base["admin_h"]
    kitchen_id = str(seed_base["kitchen"].id)

    actions = []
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
        ref = (
            await client.post(
                f"/orders/{o['id']}/payment/select",
                headers=cust_h,
                json={"method": "upi"},
            )
        ).json()["provider_reference"]
        raw, h = sign_upi_webhook(
            {"provider_reference": ref, "status": "succeeded", "amount": o["total_amount"]}
        )
        await client.post("/webhooks/upi", content=raw, headers=h)
        await client.post(f"/orders/{o['id']}/kitchen/accept", headers=kit_h)
        r = await client.post(
            f"/orders/{o['id']}/kitchen/cancel",
            headers=kit_h,
            json={"reason": f"Incident #{i + 1}"},
        )
        assert r.status_code == 200
        inc = (await client.get(f"/operations/kitchens/{kitchen_id}/incidents", headers=adm_h)).json()[0]
        actions.append(inc["action_taken"])

        if i == 1:
            # On 2nd incident (reduced_visibility), discovery flags has_visibility_penalty=True
            disc = (await client.get("/customer/kitchens?lat=12.9784&lng=77.6408")).json()
            assert "has_visibility_penalty" not in disc[0]

    assert actions == ["warning", "reduced_visibility", "suspended"]
    # 3rd incident auto-suspended the kitchen -> removed from public discovery
    assert (await client.get("/customer/kitchens?lat=12.9784&lng=77.6408")).json() == []