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
        dp_h = login(client, "9741288320", "Delivery123!")
        adm_h = login(client, "9000000001", "AdminPass123!")

        # 1. Role-scoped GET /orders
        r_cust = client.get(f"{BASE}/orders", headers=cust_h)
        assert r_cust.status_code == 200 and len(r_cust.json()) > 0, r_cust.text
        r_kit = client.get(f"{BASE}/orders?status=delivered", headers=kit_h)
        assert r_kit.status_code == 200 and all(o["status"] == "delivered" for o in r_kit.json()), r_kit.text
        r_dp = client.get(f"{BASE}/orders", headers=dp_h)
        assert r_dp.status_code == 200, r_dp.text
        print(
            f"OK: GET /orders scoped -> customer={len(r_cust.json())}, "
            f"kitchen_delivered={len(r_kit.json())}, delivery={len(r_dp.json())}"
        )

        # 2. Kitchen owner GET /kitchen/me
        r_kme = client.get(f"{BASE}/kitchen/me", headers=kit_h)
        assert r_kme.status_code == 200, r_kme.text
        kme = r_kme.json()
        assert kme["kitchen"]["name"] == "Meenakshi's Dakshin Rasoi"
        assert len(kme["menu_items"]) >= 1
        print(f"OK: GET /kitchen/me -> {kme['kitchen']['name']} ({len(kme['menu_items'])} menu items)")

        # 3. Delivery partner GET /delivery/me & GET /delivery/active
        r_dme = client.get(f"{BASE}/delivery/me", headers=dp_h)
        assert r_dme.status_code == 200 and r_dme.json()["full_name"] == "Vikram Nair", r_dme.text
        r_act = client.get(f"{BASE}/delivery/active", headers=dp_h)
        assert r_act.status_code == 200, r_act.text
        print(f"OK: GET /delivery/me & /delivery/active -> partner={r_dme.json()['full_name']}, active={r_act.json()}")

        # 4. Admin queue & audit logs + RBAC rejection for non-admin
        assert client.get(f"{BASE}/admin/kitchen-applications", headers=cust_h).status_code == 403
        assert client.get(f"{BASE}/admin/audit-logs", headers=kit_h).status_code == 403

        r_apps = client.get(f"{BASE}/admin/kitchen-applications", headers=adm_h)
        assert r_apps.status_code == 200 and len(r_apps.json()) >= 1, r_apps.text
        r_logs = client.get(f"{BASE}/admin/audit-logs", headers=adm_h)
        assert r_logs.status_code == 200 and len(r_logs.json()) >= 1, r_logs.text
        print(
            f"OK: Admin endpoints & RBAC -> applications={len(r_apps.json())}, audit_logs={len(r_logs.json())}"
        )

        print("\nALL BRIDGE ENDPOINTS PASSED.")


if __name__ == "__main__":
    main()