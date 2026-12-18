import secrets
from typing import Any

import httpx

from app.integrations.base import ProviderError, PushDeliveryResult


class DevPushProvider:
    """Offline push notification stub used in local dev and tests."""

    async def send(
        self,
        *,
        tokens: list[str],
        title: str,
        body: str,
        data: dict[str, str] | None = None,
    ) -> PushDeliveryResult:
        invalid = [t for t in tokens if t.startswith("INVALID_")]
        valid = [t for t in tokens if not t.startswith("INVALID_")]
        if not valid:
            return PushDeliveryResult(
                invalid_tokens=invalid,
                permanent_errors=["Push provider rejected device token"],
            )
        return PushDeliveryResult(
            provider_reference=f"PUSH_DEV_{secrets.token_hex(6).upper()}",
            delivered_tokens=valid,
            invalid_tokens=invalid,
        )


class ExpoPushProvider:
    """Expo Push API v2 adapter covering Android (FCM) and iOS (APNs) Expo clients."""

    def __init__(
        self,
        *,
        access_token: str | None = None,
        endpoint_url: str = "https://exp.host/--/api/v2/push/send",
        timeout_seconds: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._access_token = access_token
        self._endpoint_url = endpoint_url
        self._timeout_seconds = timeout_seconds
        self._transport = transport

    async def send(
        self,
        *,
        tokens: list[str],
        title: str,
        body: str,
        data: dict[str, str] | None = None,
    ) -> PushDeliveryResult:
        headers = {
            "Accept": "application/json",
            "Accept-Encoding": "gzip, deflate",
            "Content-Type": "application/json",
        }
        if self._access_token:
            headers["Authorization"] = f"Bearer {self._access_token}"

        messages: list[dict[str, Any]] = [
            {
                "to": token,
                "title": title,
                "body": body,
                "sound": "default",
                "data": data or {},
            }
            for token in tokens
        ]

        try:
            async with httpx.AsyncClient(
                timeout=self._timeout_seconds, transport=self._transport
            ) as client:
                resp = await client.post(self._endpoint_url, headers=headers, json=messages)
        except httpx.TimeoutException as exc:
            raise ProviderError("EXPO_TIMEOUT", f"Expo Push request timed out: {exc}", retryable=True) from exc
        except httpx.HTTPError as exc:
            raise ProviderError("EXPO_NETWORK_ERROR", f"Expo Push network error: {exc}", retryable=True) from exc

        if resp.status_code == 429 or resp.status_code >= 500:
            raise ProviderError(
                "EXPO_TRANSIENT_ERROR",
                f"Expo Push returned HTTP {resp.status_code}",
                retryable=True,
            )
        if resp.status_code >= 400:
            raise ProviderError(
                "EXPO_REJECTED",
                f"Expo Push rejected request (HTTP {resp.status_code}): {resp.text[:300]}",
                retryable=False,
            )

        try:
            payload = resp.json()
        except ValueError as exc:
            raise ProviderError("EXPO_BAD_JSON", "Expo Push returned non-JSON response", retryable=True) from exc

        tickets = payload.get("data")
        if not isinstance(tickets, list):
            raise ProviderError("EXPO_BAD_PAYLOAD", "Expo Push response missing ticket list", retryable=True)

        result = PushDeliveryResult()
        for token, ticket in zip(tokens, tickets, strict=False):
            if not isinstance(ticket, dict):
                result.retryable_errors.append("Malformed ticket in Expo response")
                continue

            if ticket.get("status") == "ok":
                result.delivered_tokens.append(token)
                ticket_id = ticket.get("id")
                if result.provider_reference is None and isinstance(ticket_id, str) and ticket_id:
                    result.provider_reference = ticket_id
            else:
                details = ticket.get("details") or {}
                err_code = details.get("error") if isinstance(details, dict) else None
                msg = str(ticket.get("message") or err_code or "Expo push delivery error")
                if err_code == "DeviceNotRegistered":
                    result.invalid_tokens.append(token)
                    result.permanent_errors.append(msg)
                elif err_code in ("MessageRateExceeded", "ExpoError", None):
                    result.retryable_errors.append(msg)
                else:
                    result.permanent_errors.append(msg)

        return result