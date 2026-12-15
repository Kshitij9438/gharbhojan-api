import hashlib
import hmac
import json
import os
import secrets
import time
from decimal import Decimal

import httpx
from app.core.config import settings

BASE = "http://localhost:8000/api/v1"


def login(client: httpx.Client, phone: str, password: str) -> dict[str, str]:
    r = client.post(f"{BASE}/auth/login", json={"phone": phone, "password": password})
    r.raise_for_status()
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def signed_webhook(client: httpx.Client, payload: dict, *, bad_sig: bool = False) -> httpx.Response:
    raw = json.dumps(payload).encode("utf-8")
    sig = hmac.new(settings.upi_webhook_secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    if bad_sig:
        sig = "0" * 64
    return client.post(
        f"{BASE}/webhooks/upi",
        content=raw,
        headers={"Content-Type": "application/json", "X-Webhook-Signature": sig},
    )


def wait_for_refund_completed(client: httpx.Client, url: str, headers: dict[str, str]) -> dict:
    for _ in range(15):
        rows = client.get(url, headers=headers).json()
        if rows and rows[0]["status"] == "completed":
            return rows[0]
        time.sleep(0.3)
    raise AssertionError(f"Refund did not complete in time at {url}: {rows}")


def main() -> None:
    with httpx.Client(timeout=10.0) as client:
        cust_h = login(client, "9845023190", "Customer123!")
        kit_h = login(client, "9880144512", "Kitchen123!")
        adm_h = login(client, "9000000001", "AdminPass123!")

        address_id = client.get(f"{BASE}/auth/addresses", headers=cust_h).json()[0]["id"]
        kitchen = client.get(f"{BASE}/kitchen/me", headers=kit_h).json()["kitchen"]
        menu_item = client.get(f"{BASE}/customer/kitchens/{kitchen['id']}/menu").json()[0]

        # ------------------------------------------------------------------
        # BUG 1 + BUG 4 + BUG 6: Subscription payment gate, HMAC, amount check,
        # ledger credit ONLY after paid, cancellation refund + ledger reversal
        # ------------------------------------------------------------------
        before_balance = Decimal(client.get(f"{BASE}/ledger/kitchen/me", headers=kit_h).json()["pending_payable_balance"])

        r_plan = client.post(
            f"{BASE}/subscriptions/plans",
            headers=kit_h,
            json={
                "title": "Patch1 Verified Lunch Plan (20 Days)",
                "plan_type": "monthly",
                "slots": ["Lunch"],
                "duration_days": 20,
                "price": "2000.00",
                "per_meal_price": "100.00",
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
        assert sub["status"] == "pending_payment", sub
        sub_ref = sub["payment_reference"]
        assert sub_ref is not None

        # Kitchen ledger must NOT have been credited before payment
        unpaid_balance = Decimal(client.get(f"{BASE}/ledger/kitchen/me", headers=kit_h).json()["pending_payable_balance"])
        assert unpaid_balance == before_balance, f"Premature credit! {before_balance} -> {unpaid_balance}"

        # Bug 6: Bad HMAC must fail with 401; wrong amount must fail with 422
        assert signed_webhook(client, {"provider_reference": sub_ref, "status": "succeeded", "amount": "2000.00"}, bad_sig=True).status_code == 401
        assert signed_webhook(client, {"provider_reference": sub_ref, "status": "succeeded", "amount": "1.00"}).status_code == 422

        # Valid signed webhook activates subscription and credits ledger (2000 - 12% = 1760)
        wh = signed_webhook(client, {"provider_reference": sub_ref, "status": "succeeded", "amount": "2000.00"})
        assert wh.status_code == 200 and wh.json()["subscription_status"] == "active", wh.text

        paid_balance = Decimal(client.get(f"{BASE}/ledger/kitchen/me", headers=kit_h).json()["pending_payable_balance"])
        assert paid_balance == before_balance + Decimal("1760.00"), f"Expected +1760, got {paid_balance - before_balance}"
        print("OK [Bug 1 & 6]: HMAC + amount verified; subscription activates & credits kitchen only after payment")

        # Cancel subscription -> pro-rata refund completes via arq worker AND reverses kitchen ledger
        r_can = client.post(f"{BASE}/subscriptions/{sub['id']}/cancel", headers=cust_h)
        assert r_can.status_code == 200 and r_can.json()["refund_initiated"] is True, r_can.text

        sub_refund = wait_for_refund_completed(client, f"{BASE}/subscriptions/{sub['id']}/refunds", cust_h)
        assert Decimal(sub_refund["amount"]) == Decimal("2000.00")
        assert sub_refund["provider_refund_ref"].startswith("RFND_DEV_")

        after_cancel_balance = Decimal(client.get(f"{BASE}/ledger/kitchen/me", headers=kit_h).json()["pending_payable_balance"])
        assert after_cancel_balance == before_balance, f"Ledger not reversed: {after_cancel_balance} != {before_balance}"
        print(f"OK [Bug 1 & 4]: Subscription cancel reversed ledger & completed refund ({sub_refund['provider_refund_ref']})")

        # ------------------------------------------------------------------
        # BUG 2: Platform fee actually deducted during payout settlement
        # ------------------------------------------------------------------
        # Subscribe & pay a second 2000 plan (net +1760), charge 500 platform fee -> net payout must be 1260
        sub2 = client.post(
            f"{BASE}/subscriptions",
            headers=cust_h,
            json={"plan_id": plan_id, "address_id": address_id, "payment_option": "full_plan"},
        ).json()
        signed_webhook(client, {"provider_reference": sub2["payment_reference"], "status": "succeeded", "amount": "2000.00"}).raise_for_status()

        r_fee = client.post(
            f"{BASE}/ledger/admin/platform-fee",
            headers=adm_h,
            json={"kitchen_id": kitchen["id"], "amount": "500.00", "description": "Patch1 Platform Fee"},
        )
        assert r_fee.status_code == 201 and r_fee.json()["payout_status"] == "pending", r_fee.text

        pending_before_settle = Decimal(client.get(f"{BASE}/ledger/kitchen/me", headers=kit_h).json()["pending_payable_balance"])
        assert pending_before_settle == before_balance + Decimal("1260.00"), pending_before_settle

        r_settle = client.post(
            f"{BASE}/ledger/admin/settle-payout",
            headers=adm_h,
            json={"kitchen_id": kitchen["id"], "provider_reference": f"PAYOUT_P1_{secrets.token_hex(4).upper()}"},
        )
        assert r_settle.status_code == 201, r_settle.text
        assert Decimal(r_settle.json()["amount"]) == pending_before_settle
        assert Decimal(client.get(f"{BASE}/ledger/kitchen/me", headers=kit_h).json()["pending_payable_balance"]) == Decimal("0.00")
        print(f"OK [Bug 2]: Platform fee ₹500 actually deducted from payout (settled ₹{r_settle.json()['amount']})")

        # ------------------------------------------------------------------
        # BUG 3 + BUG 4: Customer starts UPI, switches to COD, then late UPI
        # webhook arrives -> auto-refund initiated and completed by arq
        # ------------------------------------------------------------------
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
        assert ord_r.status_code == 201, ord_r.text
        order = ord_r.json()
        order_id = order["id"]
        order_total = order["total_amount"]

        client.post(f"{BASE}/orders/{order_id}/kitchen/accept", headers=kit_h).raise_for_status()
        upi_ref = client.post(
            f"{BASE}/orders/{order_id}/payment/select", headers=cust_h, json={"method": "upi"}
        ).json()["provider_reference"]

        # Customer switches to COD before UPI settles
        cod_r = client.post(
            f"{BASE}/orders/{order_id}/payment/select", headers=cust_h, json={"method": "cod"}
        )
        assert cod_r.status_code == 200 and cod_r.json()["order"]["status"] == "payment_confirmed", cod_r.text

        # Late UPI webhook arrives after order already switched to COD -> must auto-refund
        late_wh = signed_webhook(
            client,
            {"provider_reference": upi_ref, "status": "succeeded", "amount": order_total},
        )
        assert late_wh.status_code == 200 and late_wh.json()["status"] == "late_payment_refund_initiated", late_wh.text

        ord_refund = wait_for_refund_completed(client, f"{BASE}/orders/{order_id}/refunds", cust_h)
        assert Decimal(ord_refund["amount"]) == Decimal(order_total)
        assert ord_refund["provider_refund_ref"].startswith("RFND_DEV_")
        print(f"OK [Bug 3 & 4]: Conflicting late UPI after COD switch auto-refunded & completed ({ord_refund['provider_refund_ref']})")

        print("\nALL PATCH 1 CHECKS PASSED.")


if __name__ == "__main__":
    main()