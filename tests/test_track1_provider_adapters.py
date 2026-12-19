import hashlib
import hmac
import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select

from app.core.config import Settings
from app.domain.notifications import create_notification
from app.integrations import (
    DevPaymentProvider,
    DevPushProvider,
    DevStorageProvider,
    ExpoPushProvider,
    FallbackRoutingProvider,
    GoogleRoutesProvider,
    HaversineRoutingProvider,
    OsrmRoutingProvider,
    RazorpayPaymentProvider,
    S3SigV4StorageProvider,
    reset_providers,
    set_providers,
)
from app.models import (
    Notification,
    NotificationCategory,
    NotificationDeliveryStatus,
    Refund,
    RefundStatus,
    UserDeviceToken,
)
from app.workers.tasks import deliver_push_notification, process_refund, sweep_overdue_timers


@pytest.fixture(autouse=True)
def _restore_default_providers():
    reset_providers()
    yield
    reset_providers()


def test_settings_rejects_incomplete_live_provider_credentials():
    base = {
        "database_url": "postgresql+asyncpg://u:p@localhost:5432/db",
        "redis_url": "redis://localhost:6379/0",
        "jwt_secret": "x" * 32,
        "upi_webhook_secret": "y" * 16,
    }
    with pytest.raises(ValueError, match="RAZORPAY_KEY_ID"):
        Settings(**base, payment_provider="razorpay")
    with pytest.raises(ValueError, match="STORAGE_BUCKET"):
        Settings(**base, storage_provider="s3")
    with pytest.raises(ValueError, match="GOOGLE_MAPS_API_KEY"):
        Settings(**base, routing_provider="google")
    with pytest.raises(ValueError, match="OSRM_BASE_URL"):
        Settings(**base, routing_provider="osrm")


async def test_razorpay_intent_webhook_and_refund_backoff_retry(client, seed_base, db_session, fake_arq):
    cust_h, kit_h, adm_h = seed_base["cust_h"], seed_base["kit_h"], seed_base["admin_h"]
    webhook_secret = "rzp_wh_secret_999"
    refund_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal refund_calls
        if request.method == "POST" and request.url.path == "/v1/orders":
            return httpx.Response(200, json={"id": "order_RZP_TEST_001"})
        if request.method == "GET" and request.url.path == "/v1/orders/order_RZP_TEST_001/payments":
            return httpx.Response(200, json={"items": [{"id": "pay_RZP_CAP_001", "status": "captured"}]})
        if request.method == "POST" and request.url.path == "/v1/payments/pay_RZP_CAP_001/refund":
            refund_calls += 1
            if refund_calls == 1:
                return httpx.Response(503, json={"error": {"description": "temporary outage"}})
            return httpx.Response(200, json={"id": "rfnd_RZP_OK_001"})
        return httpx.Response(404)

    rzp = RazorpayPaymentProvider(
        key_id="rzp_test_key",
        key_secret="rzp_test_secret",
        webhook_secret=webhook_secret,
        transport=httpx.MockTransport(handler),
    )
    set_providers(payment=rzp)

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
        await client.post(f"/orders/{order['id']}/payment/select", headers=cust_h, json={"method": "upi"})
    ).json()
    assert sel["provider_reference"] == "order_RZP_TEST_001"
    assert sel["checkout_payload"]["razorpay_order_id"] == "order_RZP_TEST_001"

    wh_body = json.dumps(
        {
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_RZP_CAP_001",
                        "order_id": "order_RZP_TEST_001",
                        "amount": int(Decimal(order["total_amount"]) * 100),
                    }
                }
            },
        }
    ).encode("utf-8")
    sig = hmac.new(webhook_secret.encode("utf-8"), wh_body, hashlib.sha256).hexdigest()
    wh = await client.post(
        "/webhooks/upi",
        content=wh_body,
        headers={"Content-Type": "application/json", "X-Razorpay-Signature": sig},
    )
    assert wh.status_code == 200 and wh.json()["order_status"] == "waiting_acceptance"

    acc = await client.post(f"/orders/{order['id']}/kitchen/accept", headers=kit_h)
    assert acc.status_code == 200 and acc.json()["status"] == "payment_confirmed"

    # Cancel -> creates refund -> 1st attempt fails transiently (503) and schedules backoff
    await client.post(f"/orders/{order['id']}/kitchen/cancel", headers=kit_h, json={"reason": "Out of ingredients"})
    refund_row = (
        await db_session.execute(select(Refund).where(Refund.order_id == uuid.UUID(order["id"])))
    ).scalar_one()
    refund_id = refund_row.id

    res1 = await process_refund({"redis": fake_arq}, str(refund_id))
    assert res1 == "retry_scheduled"

    db_session.expire_all()
    r_after_fail = (await db_session.execute(select(Refund).where(Refund.id == refund_id))).scalar_one()
    assert r_after_fail.status == RefundStatus.INITIATED
    assert r_after_fail.attempt_count == 1
    assert r_after_fail.next_retry_at is not None

    # Move next_retry_at into the past and run sweep -> 2nd attempt succeeds!
    r_after_fail.next_retry_at = datetime.now(UTC) - timedelta(seconds=5)
    r_after_fail.created_at = datetime.now(UTC) - timedelta(seconds=30)
    await db_session.commit()

    swept = await sweep_overdue_timers({"redis": fake_arq})
    assert swept["stuck_refunds_processed"] == 1

    db_session.expire_all()
    r_done = (await db_session.execute(select(Refund).where(Refund.id == refund_id))).scalar_one()
    assert r_done.status == RefundStatus.COMPLETED
    assert r_done.provider_refund_ref == "rfnd_RZP_OK_001"
    assert adm_h  # keep fixture referenced


async def test_expo_push_deactivates_dead_token_and_retries_transient_error(db_session, fake_arq):
    customer = (
        await db_session.execute(
            select(UserDeviceToken).limit(1)
        )
    ).scalar_one_or_none()
    assert customer is None  # clean_tables truncates between tests

    from app.core.security import hash_password
    from app.models import User, UserRole

    user = User(
        role=UserRole.CUSTOMER,
        full_name="Push Test User",
        phone="9988776655",
        password_hash=hash_password("Password123!"),
    )
    db_session.add(user)
    await db_session.flush()

    dead_tok = UserDeviceToken(user_id=user.id, platform="android", token="ExponentPushToken[DEAD]", is_active=True)
    live_tok = UserDeviceToken(user_id=user.id, platform="ios", token="ExponentPushToken[LIVE]", is_active=True)
    db_session.add_all([dead_tok, live_tok])

    notif = await create_notification(
        db_session,
        user_id=user.id,
        category=NotificationCategory.ORDER,
        title="Order update",
        body="Your meal is ready",
        is_transactional=True,
    )
    await db_session.commit()

    call_num = 0

    def expo_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_num
        call_num += 1
        if call_num == 1:
            return httpx.Response(503, json={"error": "unavailable"})
        return httpx.Response(
            200,
            json={
                "data": [
                    {"status": "error", "details": {"error": "DeviceNotRegistered"}},
                    {"status": "ok", "id": "expo_ticket_999"},
                ]
            },
        )

    set_providers(push=ExpoPushProvider(transport=httpx.MockTransport(expo_handler)))

    assert await deliver_push_notification({"redis": fake_arq}, str(notif.id)) == "retry_scheduled"
    notif_id = notif.id        # right after the commit that creates it
    user_id = user.id
    #live_id = live_tok.id
    db_session.expire_all()
    n1 = (await db_session.execute(select(Notification).where(Notification.id == notif_id))).scalar_one()
    assert n1.delivery_status == NotificationDeliveryStatus.QUEUED
    assert n1.attempt_count == 1

    assert await deliver_push_notification({"redis": fake_arq}, str(notif_id)) == "delivered"
    db_session.expire_all()
    n2 = (await db_session.execute(select(Notification).where(Notification.id == notif_id))).scalar_one()
    assert n2.delivery_status == NotificationDeliveryStatus.SENT
    assert n2.provider_reference == "expo_ticket_999"

    tokens = (
        await db_session.execute(select(UserDeviceToken).where(UserDeviceToken.user_id == user_id))
    ).scalars().all()
    token_map = {t.token: t.is_active for t in tokens}
    assert token_map["ExponentPushToken[DEAD]"] is False
    assert token_map["ExponentPushToken[LIVE]"] is True


async def test_uploads_presign_s3_sigv4_and_routing_google_osrm_fallback(client, seed_base):
    cust_h, kit_h, adm_h = seed_base["cust_h"], seed_base["kit_h"], seed_base["admin_h"]

    # 1. Presign RBAC & validation + S3 SigV4 URL generation
    storage = S3SigV4StorageProvider(
        bucket="gharbhojan-docs",
        region="auto",
        endpoint_url="https://acc123.r2.cloudflarestorage.com",
        access_key_id="AKIA_TEST_KEY",
        secret_access_key="SECRET_TEST_KEY",
        public_base_url="https://pub.gharbhojan.local",
    )
    set_providers(storage=storage)

    r_forbidden = await client.post(
        "/uploads/presign",
        headers=cust_h,
        json={"purpose": "verification_document", "content_type": "application/pdf", "file_size_bytes": 1024},
    )
    assert r_forbidden.status_code == 403

    r_ok = await client.post(
        "/uploads/presign",
        headers=kit_h,
        json={"purpose": "verification_document", "content_type": "application/pdf", "file_size_bytes": 2048},
    )
    assert r_ok.status_code == 201
    up = r_ok.json()
    assert up["file_key"].startswith(f"private/verification/{seed_base['owner'].id}/")
    assert "X-Amz-Signature=" in up["upload_url"]
    assert up["public_url"] is None

    # 2. Google Routes API + OSRM + automatic fallback to Haversine on timeout
    def google_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"routes": [{"distanceMeters": 3450, "duration": "720s"}]})

    google_prov = GoogleRoutesProvider(api_key="AIza_test", transport=httpx.MockTransport(google_handler))
    set_providers(routing=FallbackRoutingProvider(google_prov))

    q_google = await client.post(
        "/orders/quote",
        headers=cust_h,
        json={
            "kitchen_id": str(seed_base["kitchen"].id),
            "address_id": str(seed_base["address"].id),
            "items": [{"menu_item_id": str(seed_base["menu_item"].id), "quantity": 1}],
        },
    )
    assert q_google.status_code == 200
    assert Decimal(q_google.json()["distance_km"]) == Decimal("3.45")
    assert q_google.json()["routing_provider"] == "google"
    assert q_google.json()["estimated_travel_mins"] == 12

    def osrm_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": "Ok", "routes": [{"distance": 2800, "duration": 600}]})

    osrm_prov = OsrmRoutingProvider(base_url="https://osrm.local", transport=httpx.MockTransport(osrm_handler))
    set_providers(routing=FallbackRoutingProvider(osrm_prov))

    q_osrm = await client.post(
        "/orders/quote",
        headers=cust_h,
        json={
            "kitchen_id": str(seed_base["kitchen"].id),
            "address_id": str(seed_base["address"].id),
            "items": [{"menu_item_id": str(seed_base["menu_item"].id), "quantity": 1}],
        },
    )
    assert q_osrm.status_code == 200
    assert Decimal(q_osrm.json()["distance_km"]) == Decimal("2.80")
    assert q_osrm.json()["routing_provider"] == "osrm"

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("upstream timed out")

    set_providers(
        routing=FallbackRoutingProvider(
            GoogleRoutesProvider(api_key="AIza_test", transport=httpx.MockTransport(timeout_handler))
        )
    )
    q_fallback = await client.post(
        "/orders/quote",
        headers=cust_h,
        json={
            "kitchen_id": str(seed_base["kitchen"].id),
            "address_id": str(seed_base["address"].id),
            "items": [{"menu_item_id": str(seed_base["menu_item"].id), "quantity": 1}],
        },
    )
    assert q_fallback.status_code == 200
    assert q_fallback.json()["routing_provider"] == "haversine"

    # Keep dev default classes referenced for coverage/sanity
    assert isinstance(DevPaymentProvider(webhook_secret="x" * 16), DevPaymentProvider)
    assert isinstance(DevPushProvider(), DevPushProvider)
    assert isinstance(DevStorageProvider(), DevStorageProvider)
    assert isinstance(HaversineRoutingProvider(), HaversineRoutingProvider)
    _ = adm_h