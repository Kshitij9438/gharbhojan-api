from functools import lru_cache

from app.core.config import settings
from app.integrations.base import (
    PaymentIntentResult,
    PaymentProvider,
    PresignedUpload,
    ProviderError,
    PushDeliveryResult,
    PushProvider,
    RefundResult,
    RouteEstimate,
    RoutingProvider,
    StorageProvider,
    WebhookAuthError,
    WebhookEvent,
    WebhookPayloadError,
)
from app.integrations.payments import DevPaymentProvider, RazorpayPaymentProvider
from app.integrations.push import DevPushProvider, ExpoPushProvider
from app.integrations.routing import (
    FallbackRoutingProvider,
    GoogleRoutesProvider,
    HaversineRoutingProvider,
    OsrmRoutingProvider,
)
from app.integrations.storage import DevStorageProvider, S3SigV4StorageProvider

_payment_override: PaymentProvider | None = None
_push_override: PushProvider | None = None
_storage_override: StorageProvider | None = None
_routing_override: RoutingProvider | None = None


@lru_cache(maxsize=1)
def _default_payment_provider() -> PaymentProvider:
    if settings.payment_provider == "razorpay":
        if not (settings.razorpay_key_id and settings.razorpay_key_secret and settings.razorpay_webhook_secret):
            raise RuntimeError("Razorpay credentials are not configured")
        return RazorpayPaymentProvider(
            key_id=settings.razorpay_key_id,
            key_secret=settings.razorpay_key_secret,
            webhook_secret=settings.razorpay_webhook_secret,
        )
    return DevPaymentProvider(webhook_secret=settings.upi_webhook_secret)


@lru_cache(maxsize=1)
def _default_push_provider() -> PushProvider:
    if settings.push_provider == "expo":
        return ExpoPushProvider(access_token=settings.expo_access_token)
    return DevPushProvider()


@lru_cache(maxsize=1)
def _default_storage_provider() -> StorageProvider:
    if settings.storage_provider == "s3":
        if not (
            settings.storage_bucket
            and settings.storage_endpoint_url
            and settings.storage_access_key_id
            and settings.storage_secret_access_key
        ):
            raise RuntimeError("S3/R2 storage credentials are not configured")
        return S3SigV4StorageProvider(
            bucket=settings.storage_bucket,
            region=settings.storage_region,
            endpoint_url=settings.storage_endpoint_url,
            access_key_id=settings.storage_access_key_id,
            secret_access_key=settings.storage_secret_access_key,
            public_base_url=settings.storage_public_base_url,
            default_expires_seconds=settings.storage_presign_expires_seconds,
        )
    return DevStorageProvider(default_expires_seconds=settings.storage_presign_expires_seconds)


@lru_cache(maxsize=1)
def _default_routing_provider() -> RoutingProvider:
    if settings.routing_provider == "google":
        if not settings.google_maps_api_key:
            raise RuntimeError("GOOGLE_MAPS_API_KEY is not configured")
        return FallbackRoutingProvider(
            GoogleRoutesProvider(
                api_key=settings.google_maps_api_key,
                timeout_seconds=settings.routing_timeout_seconds,
            )
        )
    if settings.routing_provider == "osrm":
        if not settings.osrm_base_url:
            raise RuntimeError("OSRM_BASE_URL is not configured")
        return FallbackRoutingProvider(
            OsrmRoutingProvider(
                base_url=settings.osrm_base_url,
                timeout_seconds=settings.routing_timeout_seconds,
            )
        )
    return HaversineRoutingProvider()


def get_payment_provider() -> PaymentProvider:
    return _payment_override if _payment_override is not None else _default_payment_provider()


def get_push_provider() -> PushProvider:
    return _push_override if _push_override is not None else _default_push_provider()


def get_storage_provider() -> StorageProvider:
    return _storage_override if _storage_override is not None else _default_storage_provider()


def get_routing_provider() -> RoutingProvider:
    return _routing_override if _routing_override is not None else _default_routing_provider()


def set_providers(
    *,
    payment: PaymentProvider | None = None,
    push: PushProvider | None = None,
    storage: StorageProvider | None = None,
    routing: RoutingProvider | None = None,
) -> None:
    """Test/runtime hook to inject custom provider adapters across routers and workers."""
    global _payment_override, _push_override, _storage_override, _routing_override
    if payment is not None:
        _payment_override = payment
    if push is not None:
        _push_override = push
    if storage is not None:
        _storage_override = storage
    if routing is not None:
        _routing_override = routing


def reset_providers() -> None:
    """Clear provider overrides and cached defaults."""
    global _payment_override, _push_override, _storage_override, _routing_override
    _payment_override = None
    _push_override = None
    _storage_override = None
    _routing_override = None
    _default_payment_provider.cache_clear()
    _default_push_provider.cache_clear()
    _default_storage_provider.cache_clear()
    _default_routing_provider.cache_clear()


__all__ = [
    "DevPaymentProvider",
    "DevPushProvider",
    "DevStorageProvider",
    "ExpoPushProvider",
    "FallbackRoutingProvider",
    "GoogleRoutesProvider",
    "HaversineRoutingProvider",
    "OsrmRoutingProvider",
    "PaymentIntentResult",
    "PaymentProvider",
    "PresignedUpload",
    "ProviderError",
    "PushDeliveryResult",
    "PushProvider",
    "RazorpayPaymentProvider",
    "RefundResult",
    "RouteEstimate",
    "RoutingProvider",
    "S3SigV4StorageProvider",
    "StorageProvider",
    "WebhookAuthError",
    "WebhookEvent",
    "WebhookPayloadError",
    "get_payment_provider",
    "get_push_provider",
    "get_routing_provider",
    "get_storage_provider",
    "reset_providers",
    "set_providers",
]