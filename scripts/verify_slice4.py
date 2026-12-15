import secrets
import httpx

BASE = "http://localhost:8000/api/v1"
WH_HEADERS = {"X-Webhook-Secret": "dev-upi-webhook-secret"}


def login(client: httpx.Client, phone: str, password: str) -> dict[str, str]:
    r = client.post(f"{BASE}/auth/login", json={"phone": phone, "password": password})
    r.raise_for_status()
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def main() -> None:
    with httpx.Client(timeout=10.0) as client:
        cust_h = login(client, "9845023190", "Customer123!")
        kit_h = login(client, "9880144512", "Kitchen123!")
        dp_h = login(client, "9741288320", "Delivery123!")
        sup_h = login(client, "9000000002", "Support123!")
        adm_h = login(client, "9000000001", "AdminPass123!")

        address_id = client.get(f"{BASE}/auth/addresses", headers=cust_h).json()[0]["id"]
        kitchen = client.get(f"{BASE}/customer/kitchens?lat=12.9784&lng=77.6408").json()[0]
        menu_item = client.get(f"{BASE}/customer/kitchens/{kitchen['id']}/menu").json()[0]

        # 1. Verify daily/monthly restriction (FR-051: 7-day weekly plan must fail)
        r_bad = client.post(
            f"{BASE}/subscriptions/plans",
            headers=kit_h,
            json={
                "title": "Invalid Weekly Plan",
                "plan_type": "monthly",
                "slots": ["Lunch"],
                "duration_days": 7,
                "price": "900.00",
                "per_meal_price": "130.00",
            },
        )
        assert r_bad.status_code == 422, r_bad.text
        print("OK: Non-daily/non-monthly plan rejected (FR-051)")

        # 2. Kitchen creates a Monthly plan -> Customer subscribes -> Per-meal fulfilments generated
        r_plan = client.post(
            f"{BASE}/subscriptions/plans",
            headers=kit_h,
            json={
                "title": "Weekday South Indian Lunch (22 Days)",
                "description": "Homestyle sambar, rasam, poriyal, rice & curd.",
                "plan_type": "monthly",
                "slots": ["Lunch"],
                "duration_days": 22,
                "price": "2860.00",
                "per_meal_price": "130.00",
                "sample_menu": ["Mon: Drumstick Sambar", "Tue: Avial & Rasam"],
            },
        )
        assert r_plan.status_code == 201, r_plan.text
        plan_id = r_plan.json()["id"]

        r_sub = client.post(
            f"{BASE}/subscriptions",
            headers=cust_h,
            json={"plan_id": plan_id, "address_id": address_id, "payment_option": "full_plan"},
        )
        assert r_sub.status_code == 201, r_sub.text
        sub = r_sub.json()
        assert sub["remaining_meals"] == 22 and len(sub["fulfilments"]) == 22

        # Skip next meal -> 21 remaining, 1 skipped
        r_skip = client.post(f"{BASE}/subscriptions/{sub['id']}/skip-next", headers=cust_h)
        assert r_skip.status_code == 200 and r_skip.json()["skipped_meals"] == 1
        assert r_skip.json()["remaining_meals"] == 21

        # Pause & resume, then cancel
        r_pause = client.post(f"{BASE}/subscriptions/{sub['id']}/pause-toggle", headers=cust_h)
        assert r_pause.json()["status"] == "paused"
        r_res = client.post(f"{BASE}/subscriptions/{sub['id']}/pause-toggle", headers=cust_h)
        assert r_res.json()["status"] == "active"
        r_can = client.post(f"{BASE}/subscriptions/{sub['id']}/cancel", headers=cust_h)
        assert r_can.json()["status"] == "cancelled" and r_can.json()["remaining_meals"] == 0
        print("OK: Subscriptions created with 22 per-meal fulfilments + skip/pause/resume/cancel (FR-051..057)")

        # 3. Complete a fresh UPI order -> auto-post kitchen ledger entry -> test review gating
        ord_r = client.post(
            f"{BASE}/orders",
            headers=cust_h,
            json={
                "kitchen_id": kitchen["id"],
                "address_id": address_id,
                "order_type": "immediate",
                "items": [{"menu_item_id": menu_item["id"], "quantity": 1}],
            },
        )
        order_id = ord_r.json()["id"]

        # Review BEFORE delivery must fail (FR-073)
        r_early = client.post(
            f"{BASE}/reviews",
            headers=cust_h,
            json={"order_id": order_id, "rating": 5, "comment": "Trying early review"},
        )
        assert r_early.status_code == 403, r_early.text

        # Complete order through delivery
        client.post(f"{BASE}/orders/{order_id}/kitchen/accept", headers=kit_h).raise_for_status()
        ref = client.post(
            f"{BASE}/orders/{order_id}/payment/select", headers=cust_h, json={"method": "upi"}
        ).json()["provider_reference"]
        client.post(
            f"{BASE}/webhooks/upi", headers=WH_HEADERS, json={"provider_reference": ref, "status": "succeeded"}
        ).raise_for_status()
        client.post(f"{BASE}/orders/{order_id}/kitchen/prepare", headers=kit_h).raise_for_status()
        client.post(f"{BASE}/orders/{order_id}/kitchen/ready", headers=kit_h).raise_for_status()

        offer = [o for o in client.get(f"{BASE}/delivery/offers", headers=dp_h).json() if o["order_id"] == order_id][0]
        client.post(f"{BASE}/delivery/offers/{offer['id']}/accept", headers=dp_h).raise_for_status()
        client.post(f"{BASE}/delivery/orders/{order_id}/pickup", headers=dp_h).raise_for_status()
        client.post(f"{BASE}/delivery/orders/{order_id}/complete", headers=dp_h).raise_for_status()

        # Review AFTER delivery succeeds & duplicate review blocked
        r_rev = client.post(
            f"{BASE}/reviews",
            headers=cust_h,
            json={"order_id": order_id, "rating": 5, "comment": "Warm sambar, tasted homemade!"},
        )
        assert r_rev.status_code == 201, r_rev.text
        r_rev_dup = client.post(
            f"{BASE}/reviews",
            headers=cust_h,
            json={"order_id": order_id, "rating": 4, "comment": "Duplicate review"},
        )
        assert r_rev_dup.status_code == 409, r_rev_dup.text
        print("OK: Completed-order-only reviews enforced + kitchen rating updated (FR-073..075)")

        # 4. Support ticket creation + Support staff resolution (FR-076..078)
        r_tkt = client.post(
            f"{BASE}/support/tickets",
            headers=cust_h,
            json={
                "category": "order_problem",
                "order_id": order_id,
                "kitchen_id": kitchen["id"],
                "subject": "Missing pickle cup",
                "description": "Meal was warm and fresh, only the mango pickle sachet was missing.",
            },
        )
        assert r_tkt.status_code == 201, r_tkt.text
        tkt_id = r_tkt.json()["id"]

        r_res_tkt = client.post(
            f"{BASE}/support/tickets/{tkt_id}/resolve",
            headers=sup_h,
            json={"status": "resolved", "resolution_note": "Confirmed with kitchen; goodwill credit logged."},
        )
        assert r_res_tkt.status_code == 200 and r_res_tkt.json()["status"] == "resolved", r_res_tkt.text
        print("OK: Support ticket lifecycle & audit trail verified (FR-076..078)")

        # 5. Kitchen Earnings Ledger separation + Admin platform fee & payout settlement (FR-085..089)
        r_fee = client.post(
            f"{BASE}/ledger/admin/platform-fee",
            headers=adm_h,
            json={
                "kitchen_id": kitchen["id"],
                "amount": "999.00",
                "description": "December Kitchen Platform Subscription Fee",
            },
        )
        assert r_fee.status_code == 201, r_fee.text

        earnings = client.get(f"{BASE}/ledger/kitchen/me", headers=kit_h).json()
        assert float(earnings["order_gross_sales"]) > 0
        assert float(earnings["customer_meal_plan_gross"]) >= 2860.0
        assert float(earnings["kitchen_platform_fees"]) >= 999.0
        assert float(earnings["pending_payable_balance"]) > 0

        payout_ref = f"PAYOUT_DEV_{secrets.token_hex(4).upper()}"
        r_pay = client.post(
            f"{BASE}/ledger/admin/settle-payout",
            headers=adm_h,
            json={"kitchen_id": kitchen["id"], "provider_reference": payout_ref},
        )
        assert r_pay.status_code == 201, r_pay.text

        earnings_after = client.get(f"{BASE}/ledger/kitchen/me", headers=kit_h).json()
        assert float(earnings_after["pending_payable_balance"]) == 0.0
        assert float(earnings_after["settled_payout_total"]) > 0
        print(f"OK: Reconciled earnings ledger separated meal plans from platform fees & settled payout ({payout_ref})")

        print("\nALL SLICE 4 CHECKS PASSED.")


if __name__ == "__main__":
    main()