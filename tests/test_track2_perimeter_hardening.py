import json
import logging
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import func, select

from app.core.config import Settings
from app.core.database import get_db
from app.core.logging import JsonFormatter, request_id_ctx
from app.core.rate_limit import check_sliding_window
from app.main import create_app
from app.models import CustomerSubscription, IdempotencyKey, Order
from app.workers.tasks import sweep_overdue_timers
from tests.conftest import FakeRedis, TestSessionLocal


def _base_settings(**overrides) -> Settings:
    params = {
        "database_url": "postgresql+asyncpg://u:p@localhost:5432/db",
        "redis_url": "redis://localhost:6379/0",
        "jwt_secret": "x" * 32,
        "upi_webhook_secret": "y" * 16,
    }
    params.update(overrides)
    return Settings(**params)


def test_production_settings_cors_and_docs_toggles():
    with pytest.raises(ValueError, match="CORS_ORIGINS"):
        _base_settings(app_env="production", cors_origins="*")

    prod_cfg = _base_settings(
        app_env="production",
        cors_origins="https://app.gharbhojan.in, https://admin.gharbhojan.in",
    )
    assert prod_cfg.docs_enabled is False
    assert prod_cfg.cors_origins_list == [
        "https://app.gharbhojan.in",
        "https://admin.gharbhojan.in",
    ]

    prod_docs_on = _base_settings(
        app_env="production",
        cors_origins="https://app.gharbhojan.in",
        enable_docs=True,
    )
    assert prod_docs_on.docs_enabled is True

    dev_cfg = _base_settings(app_env="development")
    assert dev_cfg.docs_enabled is True


async def test_production_app_disables_docs_enforces_cors_and_emits_request_id_and_json_logs(
    seed_base, fake_arq, fake_redis, caplog
):
    prod_cfg = _base_settings(
        app_env="production",
        cors_origins="https://app.gharbhojan.in",
        log_format="json",
    )
    prod_app = create_app(prod_cfg)

    async def _override_get_db():
        async with TestSessionLocal() as session:
            yield session

    prod_app.dependency_overrides[get_db] = _override_get_db
    prod_app.state.arq = fake_arq
    prod_app.state.redis = fake_redis

    transport = httpx.ASGITransport(app=prod_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        assert (await ac.get("/docs")).status_code == 404
        assert (await ac.get("/redoc")).status_code == 404
        assert (await ac.get("/openapi.json")).status_code == 404

        caplog.clear()
        with caplog.at_level(logging.INFO, logger="gharbhojan.http"):
            r_ok = await ac.get(
                "/health",
                headers={
                    "X-Request-ID": "trace-abc-123",
                    "Origin": "https://app.gharbhojan.in",
                },
            )
        assert r_ok.status_code == 200
        assert r_ok.headers["X-Request-ID"] == "trace-abc-123"
        assert r_ok.headers["X-Content-Type-Options"] == "nosniff"
        assert r_ok.headers["X-Frame-Options"] == "DENY"
        assert r_ok.headers["Referrer-Policy"] == "no-referrer"
        assert r_ok.headers.get("access-control-allow-origin") == "https://app.gharbhojan.in"

        # Unsafe X-Request-ID is replaced by a fresh sanitized UUID4 hex
        r_sanitized = await ac.get(
            "/health",
            headers={
                "X-Request-ID": "bad header with spaces!",
                "Origin": "https://evil.example",
            },
        )
        assert r_sanitized.status_code == 200
        assert len(r_sanitized.headers["X-Request-ID"]) == 32
        assert r_sanitized.headers["X-Request-ID"] != "bad header with spaces!"
        assert "access-control-allow-origin" not in r_sanitized.headers

    # Verify structured JSON log formatting with bound request_id
    http_records = [rec for rec in caplog.records if rec.name == "gharbhojan.http"]
    assert http_records
    tok = request_id_ctx.set("trace-abc-123")
    try:
        rendered = json.loads(JsonFormatter().format(http_records[0]))
    finally:
        request_id_ctx.reset(tok)
    assert rendered["request_id"] == "trace-abc-123"
    assert rendered["method"] == "GET"
    assert rendered["path"] == "/health"
    assert rendered["status_code"] == 200
    assert isinstance(rendered["duration_ms"], float)


async def test_idempotency_key_replays_orders_rejects_mismatch_and_purges_expired(
    client, seed_base, db_session, fake_arq
):
    cust_h = seed_base["cust_h"]
    order_payload = {
        "kitchen_id": str(seed_base["kitchen"].id),
        "address_id": str(seed_base["address"].id),
        "items": [{"menu_item_id": str(seed_base["menu_item"].id), "quantity": 1}],
    }

    # Invalid key format rejected before touching orders
    r_bad = await client.post(
        "/orders",
        headers={**cust_h, "Idempotency-Key": "invalid key with spaces"},
        json=order_payload,
    )
    assert r_bad.status_code == 422

    # First creation succeeds (201, not replayed)
    r1 = await client.post(
        "/orders",
        headers={**cust_h, "Idempotency-Key": "order-idem-001"},
        json=order_payload,
    )
    assert r1.status_code == 201
    assert r1.headers.get("X-Idempotency-Replayed") is None
    first_body = r1.json()
    jobs_after_first = len(fake_arq.jobs)

    # Exact retry replays original 201 payload with zero duplicate DB rows or jobs
    r2 = await client.post(
        "/orders",
        headers={**cust_h, "Idempotency-Key": "order-idem-001"},
        json=order_payload,
    )
    assert r2.status_code == 201
    assert r2.headers.get("X-Idempotency-Replayed") == "true"
    assert r2.json()["id"] == first_body["id"]
    assert r2.json()["order_code"] == first_body["order_code"]
    assert len(fake_arq.jobs) == jobs_after_first

    order_count = (await db_session.execute(select(func.count(Order.id)))).scalar_one()
    assert order_count == 1

    # Reusing the same key with a different payload fails with 409 Conflict
    r_conflict = await client.post(
        "/orders",
        headers={**cust_h, "Idempotency-Key": "order-idem-001"},
        json={
            **order_payload,
            "items": [{"menu_item_id": str(seed_base["menu_item"].id), "quantity": 2}],
        },
    )
    assert r_conflict.status_code == 409

    # Expiring the record allows maintenance sweep to purge it cleanly
    idem_row = (
        await db_session.execute(
            select(IdempotencyKey).where(IdempotencyKey.key == "order-idem-001")
        )
    ).scalar_one()
    idem_row.expires_at = datetime.now(UTC) - timedelta(minutes=5)
    await db_session.commit()

    swept = await sweep_overdue_timers({"redis": fake_arq})
    assert swept["expired_idempotency_keys_purged"] == 1

    remaining = (await db_session.execute(select(func.count(IdempotencyKey.id)))).scalar_one()
    assert remaining == 0


async def test_idempotency_key_replays_subscriptions_and_blocks_payload_conflict(
    client, seed_base, db_session, fake_arq
):
    kit_h, cust_h = seed_base["kit_h"], seed_base["cust_h"]

    plan_res = await client.post(
        "/subscriptions/plans",
        headers=kit_h,
        json={
            "title": "Weekday Homestyle Lunch",
            "description": "Fresh lunch daily",
            "plan_type": "daily",
            "slots": ["Lunch"],
            "eligible_days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
            "duration_days": 1,
            "price": "180.00",
            "per_meal_price": "180.00",
            "capacity": 10,
        },
    )
    assert plan_res.status_code == 201
    plan_id = plan_res.json()["id"]

    sub_payload = {
        "plan_id": plan_id,
        "address_id": str(seed_base["address"].id),
        "payment_option": "full_plan",
    }

    s1 = await client.post(
        "/subscriptions",
        headers={**cust_h, "Idempotency-Key": "sub-idem-001"},
        json=sub_payload,
    )
    assert s1.status_code == 201
    assert s1.headers.get("X-Idempotency-Replayed") is None
    jobs_after_first = len(fake_arq.jobs)

    s2 = await client.post(
        "/subscriptions",
        headers={**cust_h, "Idempotency-Key": "sub-idem-001"},
        json=sub_payload,
    )
    assert s2.status_code == 201
    assert s2.headers.get("X-Idempotency-Replayed") == "true"
    assert s2.json()["id"] == s1.json()["id"]
    assert s2.json()["payment_reference"] == s1.json()["payment_reference"]
    assert len(fake_arq.jobs) == jobs_after_first

    sub_count = (await db_session.execute(select(func.count(CustomerSubscription.id)))).scalar_one()
    assert sub_count == 1

    s_conflict = await client.post(
        "/subscriptions",
        headers={**cust_h, "Idempotency-Key": "sub-idem-001"},
        json={**sub_payload, "payment_option": "per_meal"},
    )
    assert s_conflict.status_code == 409


async def test_redis_sliding_window_rate_limit_enforces_429_and_fails_open_on_redis_error(
    seed_base, fake_arq
):
    # 1. Sliding window unit check across time boundary
    redis_store = FakeRedis()
    res1 = await check_sliding_window(redis_store, key="rl:test", limit=2, window_seconds=60, now_ms=1000)
    res2 = await check_sliding_window(redis_store, key="rl:test", limit=2, window_seconds=60, now_ms=2000)
    res3 = await check_sliding_window(redis_store, key="rl:test", limit=2, window_seconds=60, now_ms=3000)
    assert res1.allowed and res1.remaining == 1
    assert res2.allowed and res2.remaining == 0
    assert not res3.allowed and res3.retry_after >= 57

    # After 60s window passes, requests are allowed again
    res4 = await check_sliding_window(redis_store, key="rl:test", limit=2, window_seconds=60, now_ms=65000)
    assert res4.allowed and res4.remaining == 1

    # 2. HTTP middleware enforcement on POST /api/v1/auth/login
    rl_cfg = _base_settings(
        rate_limit_enabled=True,
        rate_limit_auth_per_minute=2,
    )
    rl_app = create_app(rl_cfg)

    async def _override_get_db():
        async with TestSessionLocal() as session:
            yield session

    rl_app.dependency_overrides[get_db] = _override_get_db
    rl_app.state.arq = fake_arq
    rl_app.state.redis = FakeRedis()

    transport = httpx.ASGITransport(app=rl_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test/api/v1") as ac:
        login_body = {"phone": "9845023190", "password": "Customer123!"}
        l1 = await ac.post("/auth/login", json=login_body)
        assert l1.status_code == 200
        assert l1.headers["X-RateLimit-Limit"] == "2"
        assert l1.headers["X-RateLimit-Remaining"] == "1"

        l2 = await ac.post("/auth/login", json=login_body)
        assert l2.status_code == 200
        assert l2.headers["X-RateLimit-Remaining"] == "0"

        l3 = await ac.post("/auth/login", json=login_body)
        assert l3.status_code == 429
        assert l3.json()["code"] == "RATE_LIMIT_EXCEEDED"
        assert int(l3.headers["Retry-After"]) >= 1
        assert l3.headers["X-RateLimit-Remaining"] == "0"
        assert "X-Request-ID" in l3.headers

        # 3. Transient Redis outage fails open instead of breaking login
        class BrokenRedis:
            def pipeline(self):
                raise RuntimeError("redis connection lost")

        rl_app.state.redis = BrokenRedis()
        l4 = await ac.post("/auth/login", json=login_body)
        assert l4.status_code == 200