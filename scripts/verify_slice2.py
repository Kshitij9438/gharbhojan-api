import httpx

BASE = "http://localhost:8000/api/v1"


def login(client: httpx.Client, phone: str, password: str) -> dict[str, str]:
    r = client.post(f"{BASE}/auth/login", json={"phone": phone, "password": password})
    r.raise_for_status()
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def main() -> None:
    with httpx.Client(timeout=10.0) as client:
        cust_h = login(client, "9845023190", "Customer123!")
        kit_h = login(client, "9880144512", "Kitchen123!")

        # 1. Ensure customer has an Indiranagar address with coordinates
        addrs = client.get(f"{BASE}/auth/addresses", headers=cust_h).json()
        if not addrs:
            r = client.post(
                f"{BASE}/auth/addresses",
                headers=cust_h,
                json={
                    "label": "Home",
                    "line1": "Flat 302, Green Terrace, 12th Main",
                    "area": "Indiranagar",
                    "city": "Bengaluru",
                    "pincode": "560038",
                    "latitude": "12.978400",
                    "longitude": "77.640800",
                    "is_default": True,
                },
            )
            r.raise_for_status()
            address_id = r.json()["id"]
        else:
            address_id = addrs[0]["id"]

        # 2. Fetch kitchen & menu item
        kitchen = client.get(f"{BASE}/customer/kitchens?lat=12.9784&lng=77.6408").json()[0]
        menu_item = client.get(f"{BASE}/customer/kitchens/{kitchen['id']}/menu").json()[0]

        # 3. Test FR-066: customer cancel BEFORE kitchen acceptance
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
        assert r.status_code == 201, r.text
        cancel_order_id = r.json()["id"]
        r = client.post(f"{BASE}/orders/{cancel_order_id}/cancel", headers=cust_h)
        assert r.status_code == 200 and r.json()["status"] == "cancelled", r.text
        print("OK: Pre-acceptance customer cancel (FR-066)")

        # 4. Place main order -> waiting_acceptance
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
        assert r.status_code == 201, r.text
        order = r.json()
        order_id = order["id"]
        assert order["status"] == "waiting_acceptance"
        print(f"OK: Order placed ({order['order_code']}) -> waiting_acceptance")

        # 5. Kitchen accepts -> payment_pending (FR-044)
        r = client.post(f"{BASE}/orders/{order_id}/kitchen/accept", headers=kit_h)
        assert r.status_code == 200 and r.json()["status"] == "payment_pending", r.text
        print("OK: Kitchen accepted -> payment_pending (5m window started)")

        # 6. Post-acceptance customer cancel must be blocked (FR-067)
        r = client.post(f"{BASE}/orders/{order_id}/cancel", headers=cust_h)
        assert r.status_code == 409 and r.json()["code"] == "CANCEL_NOT_ALLOWED", r.text
        print("OK: Post-acceptance customer cancel blocked (FR-067)")

        # 7. Kitchen preparing before payment must be blocked (FR-094)
        r = client.post(f"{BASE}/orders/{order_id}/kitchen/prepare", headers=kit_h)
        assert r.status_code == 409 and r.json()["code"] == "PAYMENT_REQUIRED", r.text
        print("OK: Prep before payment blocked (FR-094)")

        # 8. First-order COD must be blocked (FR-095)
        r = client.post(
            f"{BASE}/orders/{order_id}/payment/select",
            headers=cust_h,
            json={"method": "cod"},
        )
        assert r.status_code == 400 and r.json()["code"] == "COD_NEW_CUSTOMER_BLOCKED", r.text
        print("OK: First-order COD blocked (FR-095)")

        # 9. Customer initiates UPI -> still payment_pending until webhook (FR-046)
        r = client.post(
            f"{BASE}/orders/{order_id}/payment/select",
            headers=cust_h,
            json={"method": "upi"},
        )
        assert r.status_code == 200, r.text
        provider_ref = r.json()["provider_reference"]
        assert r.json()["order"]["status"] == "payment_pending"
        print(f"OK: UPI intent created ({provider_ref}) -> awaiting gateway webhook")

        # 10. Verified UPI webhook + duplicate idempotency check (FR-046, FR-049)
        wh_headers = {"X-Webhook-Secret": "dev-upi-webhook-secret"}
        wh_body = {"provider_reference": provider_ref, "status": "succeeded"}
        r1 = client.post(f"{BASE}/webhooks/upi", headers=wh_headers, json=wh_body)
        assert r1.status_code == 200 and r1.json()["order_status"] == "payment_confirmed", r1.text
        r2 = client.post(f"{BASE}/webhooks/upi", headers=wh_headers, json=wh_body)
        assert r2.status_code == 200 and r2.json()["status"] == "already_processed", r2.text
        print("OK: UPI webhook verified + duplicate delivery idempotent (FR-046, FR-049)")

        # 11. Kitchen prepares -> marks ready_for_pickup
        r = client.post(f"{BASE}/orders/{order_id}/kitchen/prepare", headers=kit_h)
        assert r.status_code == 200 and r.json()["status"] == "preparing", r.text
        r = client.post(f"{BASE}/orders/{order_id}/kitchen/ready", headers=kit_h)
        assert r.status_code == 200 and r.json()["status"] == "ready_for_pickup", r.text
        print("OK: Kitchen prepared & marked ready_for_pickup")

        print("\nALL SLICE 2 CHECKS PASSED.")


if __name__ == "__main__":
    main()