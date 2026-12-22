import logging
import re
import secrets

import httpx

from app.integrations.base import ProviderError, SmsDeliveryResult

logger = logging.getLogger(__name__)
_NON_DIGITS_RE = re.compile(r"\D+")


def _normalize_indian_mobile(phone: str) -> str:
    digits = _NON_DIGITS_RE.sub("", phone)
    if len(digits) == 10:
        return f"91{digits}"
    return digits


class DevSmsProvider:
    """Offline OTP SMS adapter for local dev and tests; never logs plaintext OTPs in production."""

    def __init__(self) -> None:
        self.last_otps: dict[str, str] = {}

    async def send_otp(
        self,
        *,
        phone: str,
        otp: str,
        purpose: str,
        ttl_minutes: int,
    ) -> SmsDeliveryResult:
        from app.core.config import settings

        self.last_otps[phone] = otp
        ref = f"SMS_DEV_{secrets.token_hex(6).upper()}"
        if settings.app_env == "development":
            print(f"[DEV OTP] phone={phone} purpose={purpose} otp={otp}", flush=True)
            logger.info(
                "dev_sms_otp_dispatched phone=%s purpose=%s otp=%s ref=%s",
                phone,
                purpose,
                otp,
                ref,
            )
        else:
            logger.info("dev_sms_otp_dispatched phone=%s purpose=%s ref=%s", phone, purpose, ref)
        return SmsDeliveryResult(provider_reference=ref, provider="dev")


class Msg91SmsProvider:
    """Live MSG91 Flow API v5 adapter for India DLT-compliant transactional OTP SMS."""

    def __init__(
        self,
        *,
        auth_key: str,
        template_id: str,
        sender_id: str = "GHARBH",
        endpoint_url: str = "https://control.msg91.com/api/v5/flow/",
        timeout_seconds: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._auth_key = auth_key
        self._template_id = template_id
        self._sender_id = sender_id
        self._endpoint_url = endpoint_url
        self._timeout_seconds = timeout_seconds
        self._transport = transport

    async def send_otp(
        self,
        *,
        phone: str,
        otp: str,
        purpose: str,
        ttl_minutes: int,
    ) -> SmsDeliveryResult:
        mobile = _normalize_indian_mobile(phone)
        if len(mobile) < 10:
            raise ProviderError("MSG91_INVALID_PHONE", "Invalid recipient phone number", retryable=False)

        headers = {
            "authkey": self._auth_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        body = {
            "template_id": self._template_id,
            "sender": self._sender_id,
            "short_url": "0",
            "recipients": [
                {
                    "mobiles": mobile,
                    "otp": otp,
                    "var1": otp,
                    "ttl": str(ttl_minutes),
                }
            ],
        }

        try:
            async with httpx.AsyncClient(
                timeout=self._timeout_seconds, transport=self._transport
            ) as client:
                resp = await client.post(self._endpoint_url, headers=headers, json=body)
        except httpx.TimeoutException as exc:
            raise ProviderError("MSG91_TIMEOUT", f"MSG91 request timed out: {exc}", retryable=True) from exc
        except httpx.HTTPError as exc:
            raise ProviderError("MSG91_NETWORK_ERROR", f"MSG91 network error: {exc}", retryable=True) from exc

        if resp.status_code == 429 or resp.status_code >= 500:
            raise ProviderError(
                "MSG91_TRANSIENT_ERROR",
                f"MSG91 returned HTTP {resp.status_code}",
                retryable=True,
            )
        if resp.status_code >= 400:
            raise ProviderError(
                "MSG91_REJECTED",
                f"MSG91 rejected request (HTTP {resp.status_code}): {resp.text[:300]}",
                retryable=False,
            )

        try:
            data = resp.json()
        except ValueError as exc:
            raise ProviderError("MSG91_BAD_JSON", "MSG91 returned non-JSON response", retryable=True) from exc

        if not isinstance(data, dict) or data.get("type") == "error":
            msg = str(data.get("message") if isinstance(data, dict) else "Unexpected MSG91 payload")
            raise ProviderError("MSG91_API_ERROR", msg, retryable=False)

        req_id = data.get("request_id") or data.get("message") or f"MSG91_{secrets.token_hex(6).upper()}"
        return SmsDeliveryResult(provider_reference=str(req_id), provider="msg91")