from datetime import date, timedelta
import hashlib
import hmac
import json
import secrets

import httpx

from app.core.config import settings
from app.domain.geo import ist_today

BASE = "http://localhost:8000/api/v1"


def login(client: httpx.Client, phone: str, password: str) -> dict[str, str]:
    r = client.post(f"{BASE}/auth/login", json={"phone": phone, "password": password})
    r.raise_for_status()
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def signed_webhook(client: httpx.Client, payload: dict) -> httpx.Response:
    raw = json.dumps(payload).encode("utf-8")
    sig = hmac.new(settings.upi_webhook_secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    return client.post(
        f"{BASE}/webhooks/upi",
        content=raw,
        headers={"Content-Type": "application/json", "X-Webhook-Signature": sig},
    )


def main() -> None:
    with httpx.Client(timeout=10.0) as client:
        cust_h = login(client, "9845023190", "Customer123!")
        kit_h = login(client, "9880144512", "Kitchen123!")
        dp_h = login(client, "9741288320", "Delivery123!")
        adm_h = login(client, "9000000001", "AdminPass123!")

        address_id = client.get(f"{BASE}/auth/addresses", headers=cust_h).json()[0]["id"]
        kitchen = client.get(f"{BASE}/kitchen/me", headers=kit_h).json()["kitchen"]
        menu_item = client.get(f"{BASE}/customer/kitchens/{kitchen['id']}/menu").json()[0]

        # ------------------------------------------------------------------
        # BUG 8: Admin cannot approve DRAFT or reinstate unapproved kitchen
        # ------------------------------------------------------------------
        rand_phone = f"91{secrets.randbelow(89999999) + 10000000}"
        reg = client.post(
            f"{BASE}/auth/register",
            json={
                "full_name": "Draft Kitchen Owner",
                "phone": rand_phone,
                "password": "KitchenPass123!",
                "role": "kitchen",
            },
        )
        assert reg.status_code == 201, reg.text
        new_kit_h = {"Authorization": f"Bearer {reg.json()['access_token']}"}

        locality_id = client.get(f"{BASE}/admin/localities", headers=adm_h).json()[0]["id"]
        draft_app = client.post(
            f"{BASE}/kitchen/application",
            headers=new_kit_h,
            json={
                "locality_id": locality_id,
                "name": f"Test Draft Rasoi {rand_phone[-4:]}",
                "cuisines": ["North Indian"],
                "address": "22, 8th Main, Indiranagar",
                "area": "Indiranagar",
                "city": "Bengaluru",
                "latitude": "12.976000",
                "longitude": "77.639000",
                "fssai_number": "DEMO-FSSAI-9999999999",
                "fssai_category": "Registration",
            },
        )
        assert draft_app.status_code == 201, draft_app.text
        app_id = draft_app.json()["id"]
        new_kitchen_id = draft_app.json()["kitchen_id"]

        # Approving a DRAFT application must fail with 409
        r_bad_approve = client.post(
            f"{BASE}/admin/kitchen-applications/{app_id}/decision",
            headers=adm_h,
            json={"status": "approved", "reason": "Trying to bypass submission"},
        )
        assert r_bad_approve.status_code == 409, r_bad_approve.text

        # Reinstating an unapproved kitchen must fail with 409
        r_bad_reinstate = client.post(
            f"{BASE}/admin/kitchens/{new_kitchen_id}/suspend?is_active=true&reason=Premature+activate",
            headers=adm_h,
        )
        assert r_bad_reinstate.status_code == 409, r_bad_reinstate.text

        # Upload all 4 mandatory docs, submit, then approve -> succeeds; re-deciding fails with 409
        for doc_type in ("identity_proof", "address_proof", "fssai_licence", "kitchen_photo"):
            client.post(
                f"{BASE}/kitchen/application/documents",
                headers=new_kit_h,
                json={"doc_type": doc_type, "file_key": f"docs/{new_kitchen_id}/{doc_type}.jpg"},
            ).raise_for_status()
        client.post(f"{BASE}/kitchen/application/submit", headers=new_kit_h).raise_for_status()

        r_ok_approve = client.post(
            f"{BASE}/admin/kitchen-applications/{app_id}/decision",
            headers=adm_h,
            json={"status": "approved", "reason": "All 4 documents verified"},
        )
        assert r_ok_approve.status_code == 200 and r_ok_approve.json()["status"] == "approved", r_ok_approve.text

        r_redecide = client.post(
            f"{BASE}/admin/kitchen-applications/{app_id}/decision",
            headers=adm_h,
            json={"status": "rejected", "reason": "Re-deciding terminal state"},
        )
        assert r_redecide.status_code == 409, r_redecide.text
        print("OK [Bug 8]: Admin application transitions, 4-doc approval gate & reinstate guard enforced")

        # ------------------------------------------------------------------
        # BUG 7 & BUG 9: Privacy redaction + auto-dispatch when partner goes online
        # ------------------------------------------------------------------
        # Partner goes offline first
        client.patch(f"{BASE}/delivery/availability", headers=dp_h, json={"is_online": False}).raise_for_status()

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
        assert "line1" in order["delivery_address_snapshot"]

        # Bug 7: Kitchen MUST NOT see lat, lng, line1, or landmark
        kit_order = client.get(f"{BASE}/orders/{order_id}", headers=kit_h).json()
        snap = kit_order["delivery_address_snapshot"]
        assert "lat" not in snap and "lng" not in snap and "line1" not in snap, snap
        assert snap["area"] == "Indiranagar"

        # Accept, pay, prepare, mark ready while partner is OFFLINE
        accept_r = client.post(f"{BASE}/orders/{order_id}/kitchen/accept", headers=kit_h)
        assert "lat" not in accept_r.json()["delivery_address_snapshot"]
        ref = client.post(
            f"{BASE}/orders/{order_id}/payment/select", headers=cust_h, json={"method": "upi"}
        ).json()["provider_reference"]
        signed_webhook(
            client, {"provider_reference": ref, "status": "succeeded", "amount": order["total_amount"]}
        ).raise_for_status()
        client.post(f"{BASE}/orders/{order_id}/kitchen/prepare", headers=kit_h).raise_for_status()
        client.post(f"{BASE}/orders/{order_id}/kitchen/ready", headers=kit_h).raise_for_status()

        # No offers while offline
        offers_offline = [o for o in client.get(f"{BASE}/delivery/offers", headers=dp_h).json() if o["order_id"] == order_id]
        assert not offers_offline

        # Bug 9: Partner comes online -> waiting order immediately dispatched!
        avail_r = client.patch(
            f"{BASE}/delivery/availability",
            headers=dp_h,
            json={"is_online": True, "current_lat": "12.977000", "current_lng": "77.639500"},
        )
        assert avail_r.status_code == 200 and avail_r.json()["dispatched_orders"] >= 1, avail_r.text

        offers_online = [o for o in client.get(f"{BASE}/delivery/offers", headers=dp_h).json() if o["order_id"] == order_id]
        assert len(offers_online) == 1
        # Bug 7: Pending offer must NOT contain full delivery_address; GET /orders/{id} before accept hides line1
        assert "delivery_address" not in offers_online[0], offers_online[0]
        dp_pre_accept = client.get(f"{BASE}/orders/{order_id}", headers=dp_h).json()
        assert "line1" not in dp_pre_accept["delivery_address_snapshot"]

        # Accept -> full address unlocked -> complete delivery
        client.post(f"{BASE}/delivery/offers/{offers_online[0]['id']}/accept", headers=dp_h).raise_for_status()
        dp_post_accept = client.get(f"{BASE}/orders/{order_id}", headers=dp_h).json()
        assert "line1" in dp_post_accept["delivery_address_snapshot"]
        client.post(f"{BASE}/delivery/orders/{order_id}/pickup", headers=dp_h).raise_for_status()
        client.post(f"{BASE}/delivery/orders/{order_id}/complete", headers=dp_h).raise_for_status()
        print("OK [Bug 7 & 9]: Privacy redaction (INT-004) + auto-dispatch on partner coming online verified")

        # ------------------------------------------------------------------
        # BUG 5: Subscriptions eligible_days, past start date, radius check
        # ------------------------------------------------------------------
        r_plan = client.post(
            f"{BASE}/subscriptions/plans",
            headers=kit_h,
            json={
                "title": "Mon-Fri Weekday Tiffin (20 Days)",
                "plan_type": "monthly",
                "slots": ["Lunch"],
                "eligible_days": ["Mon", "Tue", "Wed", "Thu", "Fri"],
                "duration_days": 20,
                "price": "2400.00",
                "per_meal_price": "120.00",
            },
        )
        assert r_plan.status_code == 201, r_plan.text
        plan_id = r_plan.json()["id"]

        # Past start date rejected
        r_past = client.post(
            f"{BASE}/subscriptions",
            headers=cust_h,
            json={
                "plan_id": plan_id,
                "address_id": address_id,
                "payment_option": "per_meal",
                "start_date": "2025-01-01",
            },
        )
        assert r_past.status_code == 422, r_past.text

        # Out-of-radius address (Whitefield) rejected
        far_addr = client.post(
            f"{BASE}/auth/addresses",
            headers=cust_h,
            json={
                "label": "Whitefield Office",
                "line1": "ITPL Main Road",
                "area": "Whitefield",
                "city": "Bengaluru",
                "pincode": "560066",
                "latitude": "12.969800",
                "longitude": "77.750000",
            },
        ).json()
        r_far = client.post(
            f"{BASE}/subscriptions",
            headers=cust_h,
            json={"plan_id": plan_id, "address_id": far_addr["id"], "payment_option": "per_meal"},
        )
        assert r_far.status_code == 400, r_far.text

        # Valid subscription generates 20 fulfilments strictly on Mon-Fri (no Sat=5 / Sun=6)
        r_sub = client.post(
            f"{BASE}/subscriptions",
            headers=cust_h,
            json={"plan_id": plan_id, "address_id": address_id, "payment_option": "per_meal"},
        )
        assert r_sub.status_code == 201, r_sub.text
        fulfilments = r_sub.json()["fulfilments"]
        assert len(fulfilments) == 20
        weekend_meals = [f for f in fulfilments if date.fromisoformat(f["scheduled_date"]).weekday() in (5, 6)]
        assert not weekend_meals, f"Generated weekend meals on Mon-Fri plan: {weekend_meals}"
        print("OK [Bug 5]: Subscription eligible_days, past-date & serviceability radius enforced")

        # ------------------------------------------------------------------
        # BUG 10: IST service_date & per-day capacity enforcement on fresh kitchen
        # ------------------------------------------------------------------
        client.patch(
            f"{BASE}/kitchen/ops",
            headers=new_kit_h,
            json={"is_open": True, "daily_capacity": 1},
        ).raise_for_status()
        new_item = client.post(
            f"{BASE}/kitchen/menu",
            headers=new_kit_h,
            json={
                "name": "Rajma Chawal Bowl",
                "price": "150.00",
                "category": "Lunch",
                "cuisine": "North Indian",
            },
        ).json()

        tomorrow_ist = (ist_today() + timedelta(days=1)).isoformat()
        day_after_ist = (ist_today() + timedelta(days=2)).isoformat()

        # Pre-order for today must fail (422)
        r_bad_pre = client.post(
            f"{BASE}/orders",
            headers=cust_h,
            json={
                "kitchen_id": new_kitchen_id,
                "address_id": address_id,
                "order_type": "preorder",
                "scheduled_slot": "Lunch 1:00 PM",
                "scheduled_date": ist_today().isoformat(),
                "items": [{"menu_item_id": new_item["id"], "quantity": 1}],
            },
        )
        assert r_bad_pre.status_code == 422, r_bad_pre.text

        # 1st pre-order for tomorrow succeeds (fills tomorrow's capacity=1)
        r_pre1 = client.post(
            f"{BASE}/orders",
            headers=cust_h,
            json={
                "kitchen_id": new_kitchen_id,
                "address_id": address_id,
                "order_type": "preorder",
                "scheduled_slot": "Lunch 1:00 PM",
                "scheduled_date": tomorrow_ist,
                "items": [{"menu_item_id": new_item["id"], "quantity": 1}],
            },
        )
        assert r_pre1.status_code == 201 and r_pre1.json()["service_date"] == tomorrow_ist, r_pre1.text

        # 2nd pre-order for tomorrow must be blocked by capacity=1
        r_pre2 = client.post(
            f"{BASE}/orders",
            headers=cust_h,
            json={
                "kitchen_id": new_kitchen_id,
                "address_id": address_id,
                "order_type": "preorder",
                "scheduled_slot": "Dinner 8:00 PM",
                "scheduled_date": tomorrow_ist,
                "items": [{"menu_item_id": new_item["id"], "quantity": 1}],
            },
        )
        assert r_pre2.status_code == 400 and "daily order capacity" in r_pre2.text, r_pre2.text

        # Pre-order for day-after-tomorrow succeeds because capacity is tracked per IST service_date!
        r_pre3 = client.post(
            f"{BASE}/orders",
            headers=cust_h,
            json={
                "kitchen_id": new_kitchen_id,
                "address_id": address_id,
                "order_type": "preorder",
                "scheduled_slot": "Lunch 1:00 PM",
                "scheduled_date": day_after_ist,
                "items": [{"menu_item_id": new_item["id"], "quantity": 1}],
            },
        )
        assert r_pre3.status_code == 201 and r_pre3.json()["service_date"] == day_after_ist, r_pre3.text
        print("OK [Bug 10]: IST service_date & per-date daily_capacity enforcement verified")

        print("\nALL PATCH 2 CHECKS PASSED.")


if __name__ == "__main__":
    main()