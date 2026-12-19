from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal, Protocol


class ProviderError(Exception):
    """Typed external provider failure distinguishing retryable outages from permanent rejections."""

    def __init__(self, code: str, message: str, *, retryable: bool = True) -> None:
        self.code = code
        self.message = message
        self.retryable = retryable
        super().__init__(message)


class WebhookAuthError(Exception):
    """Raised when an incoming provider webhook fails HMAC signature verification."""


class WebhookPayloadError(Exception):
    """Raised when an incoming provider webhook payload is malformed or unsupported."""


@dataclass(slots=True)
class PaymentIntentResult:
    provider_reference: str
    checkout_payload: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class RefundResult:
    provider_refund_ref: str
    status: Literal["completed", "pending"] = "completed"


@dataclass(slots=True)
class WebhookEvent:
    provider_reference: str
    status: Literal["succeeded", "failed"]
    amount: Decimal
    gateway_payment_id: str | None = None


class PaymentProvider(Protocol):
    async def create_upi_intent(
        self,
        *,
        reference_prefix: str,
        amount: Decimal,
        receipt_id: str,
        notes: dict[str, str] | None = None,
    ) -> PaymentIntentResult: ...

    async def create_refund(
        self,
        *,
        provider_payment_ref: str,
        amount: Decimal,
        reason: str,
        idempotency_key: str,
    ) -> RefundResult: ...

    def verify_and_parse_webhook(
        self,
        *,
        raw_body: bytes,
        signature_header: str,
    ) -> WebhookEvent: ...


@dataclass(slots=True)
class PushDeliveryResult:
    provider_reference: str | None = None
    delivered_tokens: list[str] = field(default_factory=list)
    invalid_tokens: list[str] = field(default_factory=list)
    retryable_errors: list[str] = field(default_factory=list)
    permanent_errors: list[str] = field(default_factory=list)


class PushProvider(Protocol):
    async def send(
        self,
        *,
        tokens: list[str],
        title: str,
        body: str,
        data: dict[str, str] | None = None,
    ) -> PushDeliveryResult: ...


@dataclass(slots=True)
class SmsDeliveryResult:
    provider_reference: str
    provider: str


class SmsProvider(Protocol):
    async def send_otp(
        self,
        *,
        phone: str,
        otp: str,
        purpose: str,
        ttl_minutes: int,
    ) -> SmsDeliveryResult: ...


@dataclass(slots=True)
class PresignedUpload:
    file_key: str
    upload_url: str
    method: str
    headers: dict[str, str]
    expires_in: int
    public_url: str | None = None


class StorageProvider(Protocol):
    def create_presigned_upload(
        self,
        *,
        file_key: str,
        content_type: str,
        max_bytes: int,
        expires_in: int | None = None,
    ) -> PresignedUpload: ...

    def create_presigned_download(
        self,
        *,
        file_key: str,
        expires_in: int | None = None,
    ) -> str: ...

    def public_url_for(self, file_key: str) -> str | None: ...


@dataclass(slots=True)
class RouteEstimate:
    distance_km: Decimal
    duration_mins: int | None
    provider: str


class RoutingProvider(Protocol):
    async def compute_route(
        self,
        *,
        origin_lat: float,
        origin_lng: float,
        dest_lat: float,
        dest_lng: float,
    ) -> RouteEstimate: ...