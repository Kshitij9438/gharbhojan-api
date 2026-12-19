import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import func, select

from app.core.config import Settings
from app.integrations import (
    DevSmsProvider,
    Msg91SmsProvider,
    ProviderError,
    reset_providers,
    set_providers,
)
from app.models import AuditLog, OtpChallenge, RefreshToken
from app.workers.tasks import sweep_overdue_timers


@pytest.fixture(autouse=True)
def _restore_default_providers():
    reset_providers()
    yield
    reset_providers()


def test_sms_settings_validation_and_msg91_adapter():
    base = {
        "database_url": "postgresql+asyncpg://u:p@localhost:5432/db",
        "redis_url": "redis://localhost:6379/0",
        "jwt_secret": "x" * 32,
        "upi_webhook_secret": "y" * 16,
    }
    with pytest.raises(ValueError, match="MSG91_AUTH_KEY"):
        Settings(**base, sms_provider="msg91")

    valid_cfg = Settings(
        **base,
        sms_provider="msg91",
        msg91_auth_key="auth_key_123",
        msg91_template_id="tpl_dlt_001",
    )
    assert valid_cfg.sms_provider == "msg91"


async def test_msg91_provider_sends_normalized_mobile_and_maps_errors():
    captured: list[dict] = []

    def ok_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authkey"] == "msg91_secret"
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"type": "success", "request_id": "msg91_req_001"})

    sms = Msg91SmsProvider(
        auth_key="msg91_secret",
        template_id="tpl_123",
        sender_id="GHARBH",
        transport=httpx.MockTransport(ok_handler),
    )
    res = await sms.send_otp(phone="9845023190", otp="123456", purpose="login", ttl_minutes=5)
    assert res.provider == "msg91"
    assert res.provider_reference == "msg91_req_001"
    assert captured[0]["recipients"][0]["mobiles"] == "919845023190"
    assert captured[0]["recipients"][0]["otp"] == "123456"

    # Transient 503 maps to retryable ProviderError
    sms_503 = Msg91SmsProvider(
        auth_key="msg91_secret",
        template_id="tpl_123",
        transport=httpx.MockTransport(lambda _req: httpx.Response(503, text="down")),
    )
    with pytest.raises(ProviderError) as exc_503:
        await sms_503.send_otp(phone="9845023190", otp="123456", purpose="login", ttl_minutes=5)
    assert exc_503.value.retryable is True

    # API error payload maps to non-retryable ProviderError
    sms_err = Msg91SmsProvider(
        auth_key="msg91_secret",
        template_id="tpl_123",
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, json={"type": "error", "message": "Invalid template"})
        ),
    )
    with pytest.raises(ProviderError) as exc_err:
        await sms_err.send_otp(phone="9845023190", otp="123456", purpose="login", ttl_minutes=5)
    assert exc_err.value.retryable is False


async def test_phone_otp_register_cooldown_attempts_and_login_flow(client, seed_base, db_session):
    sms = DevSmsProvider()
    set_providers(sms=sms)
    new_phone = "9811199999"

    # 1. Request OTP for new phone registration
    r_req = await client.post("/auth/otp/request", json={"phone": new_phone, "purpose": "register"})
    assert r_req.status_code == 200
    assert r_req.json()["provider"] == "dev"
    otp_reg = sms.last_otps[new_phone]
    assert len(otp_reg) == 6

    # Verify plaintext OTP is never stored in DB
    challenge = (
        await db_session.execute(select(OtpChallenge).where(OtpChallenge.phone == new_phone))
    ).scalar_one()
    assert challenge.otp_hash != otp_reg
    assert len(challenge.otp_hash) == 64

    # 2. Immediate resend hits per-phone cooldown (429 + Retry-After)
    r_cool = await client.post("/auth/otp/request", json={"phone": new_phone, "purpose": "register"})
    assert r_cool.status_code == 429
    assert int(r_cool.headers["Retry-After"]) >= 1

    # 3. Wrong OTP fails with 401
    wrong_otp = "000000" if otp_reg != "000000" else "999999"
    r_bad = await client.post(
        "/auth/otp/verify",
        json={"phone": new_phone, "otp": wrong_otp, "purpose": "register", "full_name": "Priya Menon"},
    )
    assert r_bad.status_code == 401

    # 4. Staff role self-registration via OTP is blocked (403); missing full_name is blocked (422)
    r_staff = await client.post(
        "/auth/otp/verify",
        json={
            "phone": new_phone,
            "otp": otp_reg,
            "purpose": "register",
            "full_name": "Fake Admin",
            "role": "admin",
        },
    )
    assert r_staff.status_code == 403

    r_noname = await client.post(
        "/auth/otp/verify",
        json={"phone": new_phone, "otp": otp_reg, "purpose": "register"},
    )
    assert r_noname.status_code == 422

    # 5. Valid OTP registers customer, stamps phone_verified_at, and returns access + refresh tokens
    r_ok = await client.post(
        "/auth/otp/verify",
        json={
            "phone": new_phone,
            "otp": otp_reg,
            "purpose": "register",
            "full_name": "Priya Menon",
            "role": "customer",
        },
    )
    assert r_ok.status_code == 200
    tok = r_ok.json()
    assert tok["access_token"]
    assert tok["refresh_token"]
    assert tok["user"]["phone_verified_at"] is not None

    me_res = await client.get("/auth/me", headers={"Authorization": f"Bearer {tok['access_token']}"})
    assert me_res.status_code == 200 and me_res.json()["phone_verified_at"] is not None

    # 6. Replaying consumed OTP fails (401)
    r_replay = await client.post(
        "/auth/otp/verify",
        json={"phone": new_phone, "otp": otp_reg, "purpose": "register", "full_name": "Priya Menon"},
    )
    assert r_replay.status_code == 401

    # 7. Existing user OTP login + max attempts lockout + suspended account block
    cust_phone = seed_base["customer"].phone
    r_login_otp = await client.post("/auth/otp/request", json={"phone": cust_phone, "purpose": "login"})
    assert r_login_otp.status_code == 200
    real_login_otp = sms.last_otps[cust_phone]
    bad_login_otp = "111111" if real_login_otp != "111111" else "222222"

    for _ in range(5):
        r_fail = await client.post(
            "/auth/otp/verify",
            json={"phone": cust_phone, "otp": bad_login_otp, "purpose": "login"},
        )
        assert r_fail.status_code == 401

    # Even the real OTP is now rejected because challenge was consumed after 5 failed attempts
    r_locked = await client.post(
        "/auth/otp/verify",
        json={"phone": cust_phone, "otp": real_login_otp, "purpose": "login"},
    )
    assert r_locked.status_code == 401

    # Backdate previous challenge so cooldown clears, request fresh OTP, and log in cleanly
    latest_ch = (
        await db_session.execute(
            select(OtpChallenge)
            .where(OtpChallenge.phone == cust_phone)
            .order_by(OtpChallenge.created_at.desc())
            .limit(1)
        )
    ).scalar_one()
    latest_ch.created_at = datetime.now(UTC) - timedelta(seconds=60)
    await db_session.commit()

    r_login_otp2 = await client.post("/auth/otp/request", json={"phone": cust_phone, "purpose": "login"})
    assert r_login_otp2.status_code == 200
    r_verified = await client.post(
        "/auth/otp/verify",
        json={"phone": cust_phone, "otp": sms.last_otps[cust_phone], "purpose": "login"},
    )
    assert r_verified.status_code == 200
    assert r_verified.json()["user"]["phone_verified_at"] is not None

    # Suspended user cannot request a login OTP (403)
    await client.patch(
        f"/admin/users/{seed_base['customer'].id}/status",
        headers=seed_base["admin_h"],
        json={"status": "suspended", "reason": "Test OTP block"},
    )
    r_susp = await client.post("/auth/otp/request", json={"phone": cust_phone, "purpose": "login"})
    assert r_susp.status_code == 403


async def test_refresh_token_rotation_reuse_detection_logout_and_admin_suspension(
    client, seed_base, db_session, fake_arq
):
    adm_h = seed_base["admin_h"]
    login_body = {"phone": seed_base["customer"].phone, "password": "Customer123!"}

    # 1. Login issues access + refresh token; rotating issues a fresh pair
    l1 = (await client.post("/auth/login", json=login_body)).json()
    rt1 = l1["refresh_token"]
    assert rt1

    rot = await client.post("/auth/refresh", json={"refresh_token": rt1})
    assert rot.status_code == 200
    rt2 = rot.json()["refresh_token"]
    assert rt2 and rt2 != rt1

    # 2. Replaying already-rotated rt1 triggers reuse detection and revokes rt2 as well
    replay = await client.post("/auth/refresh", json={"refresh_token": rt1})
    assert replay.status_code == 401
    after_reuse = await client.post("/auth/refresh", json={"refresh_token": rt2})
    assert after_reuse.status_code == 401

    # 3. Logout revokes the active refresh token
    l2 = (await client.post("/auth/login", json=login_body)).json()
    rt3 = l2["refresh_token"]
    out = await client.post(
        "/auth/logout",
        headers={"Authorization": f"Bearer {l2['access_token']}"},
        json={"refresh_token": rt3},
    )
    assert out.status_code == 204
    assert (await client.post("/auth/refresh", json={"refresh_token": rt3})).status_code == 401

    # 4. Admin suspension cascades to revoke all active refresh tokens
    l3 = (await client.post("/auth/login", json=login_body)).json()
    rt4 = l3["refresh_token"]
    susp = await client.patch(
        f"/admin/users/{seed_base['customer'].id}/status",
        headers=adm_h,
        json={"status": "suspended", "reason": "Compromised account"},
    )
    assert susp.status_code == 200
    assert (await client.post("/auth/refresh", json={"refresh_token": rt4})).status_code == 401

    audit = (
        await db_session.execute(
            select(AuditLog)
            .where(AuditLog.action == "user.status_suspended")
            .order_by(AuditLog.created_at.desc())
            .limit(1)
        )
    ).scalar_one()
    assert audit.details["revoked_refresh_tokens"] >= 1

    # 5. Cron sweep purges expired OTP challenges and expired refresh tokens
    past = datetime.now(UTC) - timedelta(minutes=10)
    db_session.add(
        OtpChallenge(
            phone="9000099999",
            purpose="login",
            otp_hash="a" * 64,
            expires_at=past,
        )
    )
    db_session.add(
        RefreshToken(
            user_id=seed_base["customer"].id,
            token_hash="b" * 64,
            expires_at=past,
        )
    )
    await db_session.commit()

    swept = await sweep_overdue_timers({"redis": fake_arq})
    assert swept["expired_otps_purged"] == 1
    assert swept["expired_refresh_tokens_purged"] >= 1

    remaining_expired_otps = (
        await db_session.execute(
            select(func.count(OtpChallenge.id)).where(OtpChallenge.expires_at <= datetime.now(UTC))
        )
    ).scalar_one()
    assert remaining_expired_otps == 0