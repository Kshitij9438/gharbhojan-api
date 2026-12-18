import hashlib
import hmac
import json
import secrets
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

import httpx
from pydantic import ValidationError

from app.integrations.base import (
    PaymentIntentResult,
    ProviderError,
    RefundResult,
    WebhookAuthError,
    WebhookEvent,
    WebhookPayloadError,
)
from app.schemas.slice2 import UpiWebhookPayload


def _to_paise(amount: Decimal) -> int:
    return int((amount * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _from_paise(paise: int) -> Decimal:
    return (Decimal(paise) / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


class DevPaymentProvider:
    """Offline deterministic payment/refund adapter used in local dev and integration tests."""

    def __init__(self, *, webhook_secret: str) -> None:
        self._webhook_secret = webhook_secret

    async def create_upi_intent(
        self,
        *,
        reference_prefix: str,
        amount: Decimal,
        receipt_id: str,
        notes: dict[str, str] | None = None,
    ) -> PaymentIntentResult:
        ref = f"{reference_prefix}_{secrets.token_hex(6).upper()}"
        return PaymentIntentResult(
            provider_reference=ref,
            checkout_payload={
                "provider": "dev",
                "reference": ref,
                "amount": str(amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
                "currency": "INR",
                "receipt_id": receipt_id,
                "notes": notes or {},
            },
        )

    async def create_refund(
        self,
        *,
        provider_payment_ref: str,
        amount: Decimal,
        reason: str,
        idempotency_key: str,
    ) -> RefundResult:
        return RefundResult(
            provider_refund_ref=f"RFND_DEV_{secrets.token_hex(6).upper()}",
            status="completed",
        )

    def verify_and_parse_webhook(
        self,
        *,
        raw_body: bytes,
        signature_header: str,
    ) -> WebhookEvent:
        expected = hmac.new(
            self._webhook_secret.encode("utf-8"),
            raw_body,
            hashlib.sha256,
        ).hexdigest()
        provided = signature_header.removeprefix("sha256=").strip()
        if not hmac.compare_digest(expected, provided):
            raise WebhookAuthError("Invalid webhook HMAC signature")

        try:
            parsed = UpiWebhookPayload.model_validate_json(raw_body)
        except ValidationError as exc:
            raise WebhookPayloadError(str(exc)) from exc

        status_val: Literal["succeeded", "failed"] = (
            "succeeded" if parsed.status == "succeeded" else "failed"
        )
        return WebhookEvent(
            provider_reference=parsed.provider_reference,
            status=status_val,
            amount=parsed.amount,
        )


class RazorpayPaymentProvider:
    """Live Razorpay Orders, Refunds, and Webhook HMAC adapter."""

    def __init__(
        self,
        *,
        key_id: str,
        key_secret: str,
        webhook_secret: str,
        base_url: str = "https://api.razorpay.com/v1",
        timeout_seconds: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._key_id = key_id
        self._key_secret = key_secret
        self._webhook_secret = webhook_secret
        self._base_url = base_url.rstrip("/")
        self._timeout_seconds = timeout_seconds
        self._transport = transport

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self._base_url,
            auth=(self._key_id, self._key_secret),
            timeout=self._timeout_seconds,
            transport=self._transport,
        )

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            async with self._client() as client:
                resp = await client.request(method, path, json=json_body)
        except httpx.TimeoutException as exc:
            raise ProviderError("RAZORPAY_TIMEOUT", f"Razorpay request timed out: {exc}", retryable=True) from exc
        except httpx.HTTPError as exc:
            raise ProviderError("RAZORPAY_NETWORK_ERROR", f"Razorpay network error: {exc}", retryable=True) from exc

        if resp.status_code == 429 or resp.status_code >= 500:
            raise ProviderError(
                "RAZORPAY_TRANSIENT_ERROR",
                f"Razorpay returned HTTP {resp.status_code}",
                retryable=True,
            )
        if resp.status_code >= 400:
            raise ProviderError(
                "RAZORPAY_REJECTED",
                f"Razorpay rejected request (HTTP {resp.status_code}): {resp.text[:300]}",
                retryable=False,
            )

        try:
            data = resp.json()
        except ValueError as exc:
            raise ProviderError("RAZORPAY_BAD_JSON", "Razorpay returned non-JSON response", retryable=True) from exc

        if not isinstance(data, dict):
            raise ProviderError("RAZORPAY_BAD_PAYLOAD", "Unexpected Razorpay JSON payload", retryable=True)
        return data

    async def create_upi_intent(
        self,
        *,
        reference_prefix: str,
        amount: Decimal,
        receipt_id: str,
        notes: dict[str, str] | None = None,
    ) -> PaymentIntentResult:
        amount_paise = _to_paise(amount)
        payload = {
            "amount": amount_paise,
            "currency": "INR",
            "receipt": f"{reference_prefix}_{receipt_id}"[:40],
            "notes": notes or {},
        }
        data = await self._request("POST", "/orders", json_body=payload)
        order_id = data.get("id")
        if not isinstance(order_id, str) or not order_id:
            raise ProviderError("RAZORPAY_MISSING_ORDER_ID", "Razorpay response missing order id", retryable=True)

        return PaymentIntentResult(
            provider_reference=order_id,
            checkout_payload={
                "provider": "razorpay",
                "key_id": self._key_id,
                "razorpay_order_id": order_id,
                "amount_paise": amount_paise,
                "currency": "INR",
            },
        )

    async def _resolve_captured_payment_id(self, order_ref: str) -> str:
        """Resolve a Razorpay order_id (order_*) to its captured payment_id (pay_*)."""
        if order_ref.startswith("pay_"):
            return order_ref
        data = await self._request("GET", f"/orders/{order_ref}/payments")
        items = data.get("items")
        if not isinstance(items, list):
            raise ProviderError(
                "RAZORPAY_NO_PAYMENTS",
                f"No payments list returned for Razorpay order {order_ref}",
                retryable=True,
            )
        for item in items:
            if isinstance(item, dict) and item.get("status") == "captured" and isinstance(item.get("id"), str):
                return item["id"]
        raise ProviderError(
            "RAZORPAY_PAYMENT_NOT_CAPTURED",
            f"No captured payment found for Razorpay order {order_ref}",
            retryable=False,
        )

    async def create_refund(
        self,
        *,
        provider_payment_ref: str,
        amount: Decimal,
        reason: str,
        idempotency_key: str,
    ) -> RefundResult:
        payment_id = await self._resolve_captured_payment_id(provider_payment_ref)
        payload = {
            "amount": _to_paise(amount),
            "speed": "normal",
            "receipt": idempotency_key[:40],
            "notes": {"reason": reason[:250], "idempotency_key": idempotency_key[:64]},
        }
        data = await self._request("POST", f"/payments/{payment_id}/refund", json_body=payload)
        refund_ref = data.get("id")
        if not isinstance(refund_ref, str) or not refund_ref:
            raise ProviderError("RAZORPAY_MISSING_REFUND_ID", "Razorpay response missing refund id", retryable=True)

        return RefundResult(provider_refund_ref=refund_ref, status="completed")

    def verify_and_parse_webhook(
        self,
        *,
        raw_body: bytes,
        signature_header: str,
    ) -> WebhookEvent:
        expected = hmac.new(
            self._webhook_secret.encode("utf-8"),
            raw_body,
            hashlib.sha256,
        ).hexdigest()
        provided = signature_header.removeprefix("sha256=").strip()
        if not hmac.compare_digest(expected, provided):
            raise WebhookAuthError("Invalid Razorpay webhook signature")

        try:
            data = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WebhookPayloadError("Invalid JSON webhook body") from exc

        if not isinstance(data, dict):
            raise WebhookPayloadError("Webhook body must be a JSON object")

        event_type = data.get("event")
        if event_type in ("payment.captured", "order.paid"):
            status_val: Literal["succeeded", "failed"] = "succeeded"
        elif event_type == "payment.failed":
            status_val = "failed"
        else:
            raise WebhookPayloadError(f"Unsupported Razorpay webhook event '{event_type}'")

        payment_entity = (data.get("payload") or {}).get("payment", {}).get("entity", {})
        if not isinstance(payment_entity, dict):
            raise WebhookPayloadError("Missing payment entity in Razorpay webhook")

        order_id = payment_entity.get("order_id")
        gateway_payment_id = payment_entity.get("id")
        amount_paise = payment_entity.get("amount")

        if not isinstance(order_id, str) or not order_id:
            raise WebhookPayloadError("Missing payment.entity.order_id in Razorpay webhook")
        if not isinstance(amount_paise, int) or amount_paise <= 0:
            raise WebhookPayloadError("Invalid payment.entity.amount in Razorpay webhook")

        return WebhookEvent(
            provider_reference=order_id,
            status=status_val,
            amount=_from_paise(amount_paise),
            gateway_payment_id=gateway_payment_id if isinstance(gateway_payment_id, str) else None,
        )