import secrets
import time
from decimal import Decimal
import httpx

BASE = "http://localhost:8000/api/v1"


def login(client: httpx.Client, phone: str, password: str) -> tuple[dict[str, str], dict]:
    r = client.post(f"{BASE}/auth/login", json={"phone": phone, "password": password})
    r.raise_for_status()
    data = r.json()
    return {"Authorization": f"Bearer {data['access_token']}"}, data["user"]


def main() -> None:
    with httpx.Client(timeout=10.0) as client:
        cust_h, cust_u = login(client, "9845023190", "Customer123!")
        kit_h, _ = login(client, "9880144512", "Kitchen123!")
        sup_h, _ = login(client, "9000000002", "Support123!")
        adm_h, _ = login(client, "9000000001", "AdminPass123!")

        kitchen = client.get(f"{BASE}/kitchen/me", headers=kit_h).json()["kitchen"]

        # 1. Admin Dashboard & Config update (NFR-016, FR-079, FR-081)
        dash = client.get(f"{BASE}/admin/dashboard", headers=adm_h)
        assert dash.status_code == 200 and "orders_by_status" in dash.json(), dash.text

        cfg_before = client.get(f"{BASE}/admin/config", headers=adm_h).json()
        r_cfg = client.patch(
            f"{BASE}/admin/config",
            headers=adm_h,
            json={"delivery_base_payout": "40.00", "cod_suspension_days": 10, "reason": "Pilot payout tuning"},
        )
        assert r_cfg.status_code == 200 and Decimal(r_cfg.json()["delivery_base_payout"]) == Decimal("40.00"), r_cfg.text
        # Restore defaults
        client.patch(
            f"{BASE}/admin/config",
            headers=adm_h,
            json={
                "delivery_base_payout": cfg_before["delivery_base_payout"],
                "cod_suspension_days": cfg_before["cod_suspension_days"],
                "reason": "Restore baseline config",
            },
        ).raise_for_status()
        print("OK [Admin Config & Dashboard]: Live config edit + operational dashboard verified")

        # 2. Admin User Provisioning & Account Suspension (FR-003, FR-083)
        dp_phone = f"92{secrets.randbelow(89999999) + 10000000}"
        r_prov = client.post(
            f"{BASE}/admin/users",
            headers=adm_h,
            json={
                "role": "delivery",
                "full_name": "Rohan Delivery",
                "phone": dp_phone,
                "password": "Delivery123!",
                "vehicle_type": "Scooter",
                "vehicle_number": "KA-01-XY-1234",
            },
        )
        assert r_prov.status_code == 201, r_prov.text
        new_dp_id = r_prov.json()["id"]
        new_dp_h, _ = login(client, dp_phone, "Delivery123!")

        # Suspend user -> existing JWT must immediately return 401
        r_susp = client.patch(
            f"{BASE}/admin/users/{new_dp_id}/status",
            headers=adm_h,
            json={"status": "suspended", "reason": "Policy test suspension"},
        )
        assert r_susp.status_code == 200 and r_susp.json()["status"] == "suspended", r_susp.text
        assert client.get(f"{BASE}/auth/me", headers=new_dp_h).status_code == 401
        print("OK [FR-003 & FR-083]: Provisioned delivery partner + suspension revoked active token")

        # 3. Kitchen Profile Edit, Menu Item Edit & Soft Delete + Discovery Search (FR-014..027)
        r_prof = client.patch(
            f"{BASE}/kitchen/profile",
            headers=kit_h,
            json={"specialty": "Traditional Sambar, Ghee Dosas & Filter Coffee"},
        )
        assert r_prof.status_code == 200 and "Filter Coffee" in r_prof.json()["specialty"], r_prof.text

        tmp_item = client.post(
            f"{BASE}/kitchen/menu",
            headers=kit_h,
            json={
                "name": "Special Mysore Pak Box",
                "price": "110.00",
                "category": "Snacks",
                "cuisine": "South Indian",
                "prep_time_mins": 15,
            },
        ).json()

        r_edit = client.patch(
            f"{BASE}/kitchen/menu/{tmp_item['id']}",
            headers=kit_h,
            json={"price": "95.00", "name": "Ghee Mysore Pak Box"},
        )
        assert r_edit.status_code == 200 and Decimal(r_edit.json()["price"]) == Decimal("95.00"), r_edit.text

        # Dish-name + max_price search must find Meenakshi's kitchen
        found = client.get(
            f"{BASE}/customer/kitchens?lat=12.9784&lng=77.6408&q=Mysore+Pak&max_price=100&veg_only=true"
        ).json()
        assert any(k["id"] == kitchen["id"] and k["estimated_prep_mins"] is not None for k in found), found

        # Soft-delete menu item -> no longer matches dish search
        r_del = client.delete(f"{BASE}/kitchen/menu/{tmp_item['id']}", headers=kit_h)
        assert r_del.status_code == 204
        found_after = client.get(f"{BASE}/customer/kitchens?lat=12.9784&lng=77.6408&q=Mysore+Pak").json()
        assert not any(k["id"] == kitchen["id"] for k in found_after)
        print("OK [FR-014..027]: Kitchen profile/menu CRUD + dish-name, veg & price discovery verified")

        # 4. Support Ownership Guard, Notes Thread (Public vs Internal) & Audited Search (FR-076..078)
        cust_orders = client.get(f"{BASE}/orders", headers=cust_h).json()
        sample_order = cust_orders[0]

        # Another customer cannot open a ticket referencing Ananya's order
        other_phone = f"93{secrets.randbelow(89999999) + 10000000}"
        other_reg = client.post(
            f"{BASE}/auth/register",
            json={"full_name": "Other Customer", "phone": other_phone, "password": "Customer123!", "role": "customer"},
        ).json()
        other_h = {"Authorization": f"Bearer {other_reg['access_token']}"}
        r_spoof = client.post(
            f"{BASE}/support/tickets",
            headers=other_h,
            json={
                "category": "order_problem",
                "order_id": sample_order["id"],
                "subject": "Spoof attempt",
                "description": "Trying to attach someone else's order",
            },
        )
        assert r_spoof.status_code == 403, r_spoof.text

        # Valid ticket + internal staff note hidden from customer
        tkt = client.post(
            f"{BASE}/support/tickets",
            headers=cust_h,
            json={
                "category": "order_problem",
                "order_id": sample_order["id"],
                "subject": "Packaging feedback",
                "description": "Lid was slightly loose on arrival.",
            },
        ).json()
        client.post(
            f"{BASE}/support/tickets/{tkt['id']}/notes",
            headers=sup_h,
            json={"body": "Internal escalation note for ops only", "is_internal": True},
        ).raise_for_status()
        client.post(
            f"{BASE}/support/tickets/{tkt['id']}/notes",
            headers=sup_h,
            json={"body": "Thanks for letting us know, we have informed the kitchen.", "is_internal": False},
        ).raise_for_status()

        cust_detail = client.get(f"{BASE}/support/tickets/{tkt['id']}", headers=cust_h).json()
        sup_detail = client.get(f"{BASE}/support/tickets/{tkt['id']}", headers=sup_h).json()
        assert len(cust_detail["notes"]) == 1 and len(sup_detail["notes"]) == 2

        search = client.get(
            f"{BASE}/support/search?phone=9845023190&order_code={sample_order['order_code']}",
            headers=sup_h,
        )
        assert search.status_code == 200 and len(search.json()["orders"]) >= 1, search.text
        print("OK [FR-076..078]: Ticket ownership guard, public/internal notes & audited support search verified")

        # 5. Notifications Preferences + Push Delivery + Inbox Read (FR-090..093)
        r_pref = client.patch(f"{BASE}/auth/me", headers=kit_h, json={"notifications_enabled": True})
        assert r_pref.status_code == 200 and r_pref.json()["notifications_enabled"] is True

        # Place a quick order so kitchen receives a notification, then cancel it
        addr_id = client.get(f"{BASE}/auth/addresses", headers=cust_h).json()[0]["id"]
        menu_item = client.get(f"{BASE}/customer/kitchens/{kitchen['id']}/menu").json()[0]
        new_ord = client.post(
            f"{BASE}/orders",
            headers=cust_h,
            json={
                "kitchen_id": kitchen["id"],
                "address_id": addr_id,
                "order_type": "immediate",
                "items": [{"menu_item_id": menu_item["id"], "quantity": 1}],
            },
        ).json()
        client.post(f"{BASE}/orders/{new_ord['id']}/cancel", headers=cust_h).raise_for_status()

        # Wait briefly for arq push delivery
        delivered_notif = None
        for _ in range(15):
            notifs = client.get(f"{BASE}/notifications?unread_only=true", headers=kit_h).json()
            matches = [n for n in notifs if n["entity_id"] == new_ord["id"]]
            if matches and matches[0]["push_delivered_at"] is not None:
                delivered_notif = matches[0]
                break
            time.sleep(0.25)
        assert delivered_notif is not None, "Notification was not delivered by arq worker"

        r_read = client.post(f"{BASE}/notifications/{delivered_notif['id']}/read", headers=kit_h)
        assert r_read.status_code == 200 and r_read.json()["is_read"] is True
        print("OK [FR-090..093]: Notification persisted, push delivered via arq & marked read")

        # 6. Manual Ledger Adjustment (FR-087)
        r_adj = client.post(
            f"{BASE}/ledger/admin/adjustment",
            headers=adm_h,
            json={"kitchen_id": kitchen["id"], "amount": "50.00", "description": "Packaging goodwill credit"},
        )
        assert r_adj.status_code == 201 and Decimal(r_adj.json()["net_amount"]) == Decimal("50.00"), r_adj.text
        print("OK [FR-087]: Audited manual ledger adjustment verified")

        print("\nALL PATCH 3 CHECKS PASSED.")


if __name__ == "__main__":
    main()