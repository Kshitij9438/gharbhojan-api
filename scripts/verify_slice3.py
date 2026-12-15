import httpx

BASE = "http://localhost:8000/api/v1"
WH_HEADERS = {"X-Webhook-Secret": "dev-upi-webhook-secret"}


def login(client: httpx.Client, phone: str, password: str) -> tuple[dict[str, str], dict]:
    r = client.post(f"{BASE}/auth/login", json={"phone": phone, "password": password})
    r.raise_for_status()
    data = r.json()
    return {"Authorization": f"Bearer {data['access_token']}"}, data["user"]


def place_and_prepare_order(
    client: httpx.Client,
    cust_h: dict[str, str],
    kit_h: dict[str, str],
    kitchen_id: str,
    address_id: str,
    menu_item_id: str,
    payment_method: str = "upi",
) -> str:
    r = client.post(
        f"{BASE}/orders",
        headers=cust_h,
        json={
            "kitchen_id": kitchen_id,
            "address_id": address_id,
            "order_type": "immediate",
            "items": [{"menu_item_id": menu_item_id, "quantity": 1}],
        },
    )
    assert r.status_code == 201, r.text
    order_id = r.json()["id"]

    r = client.post(f"{BASE}/orders/{order_id}/kitchen/accept", headers=kit_h)
    assert r.status_code == 200, r.text

    r = client.post(
        f"{BASE}/orders/{order_id}/payment/select",
        headers=cust_h,
        json={"method": payment_method},
    )
    assert r.status_code == 200, r.text

    if payment_method == "upi":
        ref = r.json()["provider_reference"]
        wh = client.post(
            f"{BASE}/webhooks/upi",
            headers=WH_HEADERS,
            json={"provider_reference": ref, "status": "succeeded"},
        )
        assert wh.status_code == 200 and wh.json()["order_status"] == "payment_confirmed", wh.text

    r = client.post(f"{BASE}/orders/{order_id}/kitchen/prepare", headers=kit_h)
    assert r.status_code == 200, r.text

    r = client.post(f"{BASE}/orders/{order_id}/kitchen/ready", headers=kit_h)
    assert r.status_code == 200 and r.json()["status"] == "ready_for_pickup", r.text
    return order_id


def find_offer_for_order(client: httpx.Client, dp_h: dict[str, str], order_id: str) -> dict:
    r = client.get(f"{BASE}/delivery/offers", headers=dp_h)
    assert r.status_code == 200, r.text
    matches = [o for o in r.json() if o["order_id"] == order_id]
    assert matches, f"No pending offer found for order {order_id}. Offers: {r.json()}"
    return matches[0]


def main() -> None:
    with httpx.Client(timeout=10.0) as client:
        cust_h, _ = login(client, "9845023190", "Customer123!")
        kit_h, _ = login(client, "9880144512", "Kitchen123!")
        dp_h, dp_user = login(client, "9741288320", "Delivery123!")
        sup_h, _ = login(client, "9000000002", "Support123!")
        adm_h, _ = login(client, "9000000001", "AdminPass123!")

        # Ensure delivery partner is online near Indiranagar
        r = client.patch(
            f"{BASE}/delivery/availability",
            headers=dp_h,
            json={"is_online": True, "current_lat": "12.977000", "current_lng": "77.639500"},
        )
        assert r.status_code == 200, r.text

        # Ensure customer address exists
        addrs = client.get(f"{BASE}/auth/addresses", headers=cust_h).json()
        address_id = addrs[0]["id"]
        kitchen = client.get(f"{BASE}/customer/kitchens?lat=12.9784&lng=77.6408").json()[0]
        menu_item = client.get(f"{BASE}/customer/kitchens/{kitchen['id']}/menu").json()[0]

        # ------------------------------------------------------------------
        # FLOW A: Full UPI Happy Path (Ready -> Auto-Dispatch -> Delivered)
        # ------------------------------------------------------------------
        order_a = place_and_prepare_order(
            client, cust_h, kit_h, kitchen["id"], address_id, menu_item["id"], "upi"
        )
        offer_a = find_offer_for_order(client, dp_h, order_a)
        assert float(offer_a["cod_amount_to_collect"]) == 0.0

        r = client.post(f"{BASE}/delivery/offers/{offer_a['id']}/accept", headers=dp_h)
        assert r.status_code == 200 and r.json()["status"] == "partner_assigned", r.text

        r = client.post(f"{BASE}/delivery/orders/{order_a}/pickup", headers=dp_h)
        assert r.status_code == 200 and r.json()["status"] == "picked_up", r.text

        r = client.post(f"{BASE}/delivery/orders/{order_a}/complete", headers=dp_h)
        assert r.status_code == 200 and r.json()["status"] == "delivered", r.text
        print("OK [Flow A]: Auto-dispatch -> accept -> pickup -> delivered")

        # ------------------------------------------------------------------
        # FLOW B: Undeliverable (Delivery-Partner Fault) -> Auto Refund
        # ------------------------------------------------------------------
        order_b = place_and_prepare_order(
            client, cust_h, kit_h, kitchen["id"], address_id, menu_item["id"], "upi"
        )
        offer_b = find_offer_for_order(client, dp_h, order_b)
        client.post(f"{BASE}/delivery/offers/{offer_b['id']}/accept", headers=dp_h).raise_for_status()
        client.post(f"{BASE}/delivery/orders/{order_b}/pickup", headers=dp_h).raise_for_status()

        r = client.post(
            f"{BASE}/delivery/orders/{order_b}/undeliverable",
            headers=dp_h,
            json={"reason": "Meal container spilled during transit"},
        )
        assert r.status_code == 200 and r.json()["status"] == "undeliverable", r.text

        r = client.post(
            f"{BASE}/operations/orders/{order_b}/attribute-undeliverable",
            headers=sup_h,
            json={
                "fault_attribution": "delivery_partner",
                "reason": "Container damaged in partner bag; full refund approved",
            },
        )
        assert r.status_code == 200 and r.json()["refund_issued"] is True, r.text

        # Duplicate attribution must fail
        r_dup = client.post(
            f"{BASE}/operations/orders/{order_b}/attribute-undeliverable",
            headers=sup_h,
            json={"fault_attribution": "delivery_partner", "reason": "Duplicate attempt"},
        )
        assert r_dup.status_code == 409, r_dup.text
        print("OK [Flow B]: Undeliverable partner-fault -> auto full refund + duplicate blocked")

        # ------------------------------------------------------------------
        # FLOW C: COD Unlocked + Customer-Fault Undeliverable (No Refund)
        # ------------------------------------------------------------------
        order_c = place_and_prepare_order(
            client, cust_h, kit_h, kitchen["id"], address_id, menu_item["id"], "cod"
        )
        offer_c = find_offer_for_order(client, dp_h, order_c)
        assert float(offer_c["cod_amount_to_collect"]) > 0.0

        client.post(f"{BASE}/delivery/offers/{offer_c['id']}/accept", headers=dp_h).raise_for_status()
        client.post(f"{BASE}/delivery/orders/{order_c}/pickup", headers=dp_h).raise_for_status()
        client.post(
            f"{BASE}/delivery/orders/{order_c}/undeliverable",
            headers=dp_h,
            json={"reason": "Customer unreachable after 3 calls"},
        ).raise_for_status()

        r = client.post(
            f"{BASE}/operations/orders/{order_c}/attribute-undeliverable",
            headers=sup_h,
            json={
                "fault_attribution": "customer",
                "reason": "Customer did not answer phone or door",
            },
        )
        assert r.status_code == 200 and r.json()["refund_issued"] is False, r.text
        print("OK [Flow C]: COD unlocked after 1st delivery + customer-fault attributed (no refund)")

        # ------------------------------------------------------------------
        # FLOW D: Partner Rejects Offer -> Escalation -> Admin Manual Assign
        # ------------------------------------------------------------------
        order_d = place_and_prepare_order(
            client, cust_h, kit_h, kitchen["id"], address_id, menu_item["id"], "upi"
        )
        offer_d = find_offer_for_order(client, dp_h, order_d)
        r = client.post(f"{BASE}/delivery/offers/{offer_d['id']}/reject", headers=dp_h)
        assert r.status_code == 200 and r.json()["status"] == "rejected_and_requeued", r.text

        # Only 1 partner seeded, so Admin manually intervenes
        r = client.post(
            f"{BASE}/operations/orders/{order_d}/manual-assign-partner",
            headers=adm_h,
            json={"partner_user_id": dp_user["id"], "reason": "Manual reassignment after rejection"},
        )
        assert r.status_code == 200 and r.json()["status"] == "partner_assigned", r.text

        # Complete Flow D so partner isn't left busy
        client.post(f"{BASE}/delivery/orders/{order_d}/pickup", headers=dp_h).raise_for_status()
        client.post(f"{BASE}/delivery/orders/{order_d}/complete", headers=dp_h).raise_for_status()
        print("OK [Flow D]: Partner rejection -> admin manual assignment -> delivered")

        # ------------------------------------------------------------------
        # FLOW E: Kitchen Post-Acceptance Cancel -> Refund + Reliability Incident
        # ------------------------------------------------------------------
        r = client.post(
            f"{BASE}/orders",
            headers=cust_h,
            json={
                "kitchen_id": kitchen["id"],
                "address_id": address_id,
                "order_type": "immediate",
                "items": [{"menu_item_id": menu_item["id"], "quantity": 1}],
            },
        )
        order_e = r.json()["id"]
        client.post(f"{BASE}/orders/{order_e}/kitchen/accept", headers=kit_h).raise_for_status()
        sel = client.post(
            f"{BASE}/orders/{order_e}/payment/select", headers=cust_h, json={"method": "upi"}
        )
        ref_e = sel.json()["provider_reference"]
        client.post(
            f"{BASE}/webhooks/upi",
            headers=WH_HEADERS,
            json={"provider_reference": ref_e, "status": "succeeded"},
        ).raise_for_status()

        r = client.post(
            f"{BASE}/orders/{order_e}/kitchen/cancel",
            headers=kit_h,
            json={"reason": "Gas cylinder ran out unexpectedly"},
        )
        assert r.status_code == 200 and r.json()["status"] == "cancelled", r.text

        incidents = client.get(
            f"{BASE}/operations/kitchens/{kitchen['id']}/incidents", headers=adm_h
        )
        assert incidents.status_code == 200 and len(incidents.json()) >= 1, incidents.text
        latest = incidents.json()[0]
        assert latest["order_id"] == order_e
        assert latest["incident_type"] == "post_acceptance_cancel"
        print(f"OK [Flow E]: Kitchen post-accept cancel -> refund + incident logged ({latest['action_taken']})")

        print("\nALL SLICE 3 CHECKS PASSED.")


if __name__ == "__main__":
    main()