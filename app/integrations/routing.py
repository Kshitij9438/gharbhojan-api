import logging
import math
from decimal import ROUND_HALF_UP, Decimal

import httpx

from app.domain.geo import haversine_km
from app.integrations.base import ProviderError, RouteEstimate, RoutingProvider

logger = logging.getLogger(__name__)


def _quantize_km(value: float) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


class HaversineRoutingProvider:
    """Offline straight-line distance calculator (zero latency, zero quota)."""

    async def compute_route(
        self,
        *,
        origin_lat: float,
        origin_lng: float,
        dest_lat: float,
        dest_lng: float,
    ) -> RouteEstimate:
        dist = haversine_km(origin_lat, origin_lng, dest_lat, dest_lng)
        # Approximate urban two-wheeler travel time (~20 km/h) with 5-minute floor
        eta_mins = max(5, math.ceil((dist / 20.0) * 60.0))
        return RouteEstimate(
            distance_km=_quantize_km(dist),
            duration_mins=eta_mins,
            provider="haversine",
        )


class GoogleRoutesProvider:
    """Google Routes API v2 (computeRoutes) adapter for India road distance & ETA."""

    def __init__(
        self,
        *,
        api_key: str,
        timeout_seconds: float = 2.0,
        endpoint_url: str = "https://routes.googleapis.com/directions/v2:computeRoutes",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._api_key = api_key
        self._timeout_seconds = timeout_seconds
        self._endpoint_url = endpoint_url
        self._transport = transport

    async def compute_route(
        self,
        *,
        origin_lat: float,
        origin_lng: float,
        dest_lat: float,
        dest_lng: float,
    ) -> RouteEstimate:
        headers = {
            "Content-Type": "application/json",
            "X-Goog-Api-Key": self._api_key,
            "X-Goog-FieldMask": "routes.distanceMeters,routes.duration",
        }
        body = {
            "origin": {"location": {"latLng": {"latitude": origin_lat, "longitude": origin_lng}}},
            "destination": {"location": {"latLng": {"latitude": dest_lat, "longitude": dest_lng}}},
            "travelMode": "DRIVE",
        }
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout_seconds, transport=self._transport
            ) as client:
                resp = await client.post(self._endpoint_url, headers=headers, json=body)
        except httpx.TimeoutException as exc:
            raise ProviderError("GOOGLE_ROUTES_TIMEOUT", f"Google Routes timed out: {exc}", retryable=True) from exc
        except httpx.HTTPError as exc:
            raise ProviderError("GOOGLE_ROUTES_NETWORK", f"Google Routes network error: {exc}", retryable=True) from exc

        if resp.status_code >= 400:
            raise ProviderError(
                "GOOGLE_ROUTES_HTTP_ERROR",
                f"Google Routes returned HTTP {resp.status_code}",
                retryable=resp.status_code >= 500 or resp.status_code == 429,
            )

        try:
            payload = resp.json()
            route = payload["routes"][0]
            meters = float(route["distanceMeters"])
            duration_str = str(route.get("duration", "0s")).rstrip("s")
            duration_secs = float(duration_str) if duration_str else 0.0
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise ProviderError(
                "GOOGLE_ROUTES_BAD_PAYLOAD",
                f"Invalid Google Routes response: {exc}",
                retryable=True,
            ) from exc

        return RouteEstimate(
            distance_km=_quantize_km(meters / 1000.0),
            duration_mins=max(1, math.ceil(duration_secs / 60.0)) if duration_secs > 0 else None,
            provider="google",
        )


class OsrmRoutingProvider:
    """Self-hosted OSRM HTTP routing adapter (OpenStreetMap road distance)."""

    def __init__(
        self,
        *,
        base_url: str,
        timeout_seconds: float = 2.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout_seconds = timeout_seconds
        self._transport = transport

    async def compute_route(
        self,
        *,
        origin_lat: float,
        origin_lng: float,
        dest_lat: float,
        dest_lng: float,
    ) -> RouteEstimate:
        url = f"{self._base_url}/route/v1/driving/{origin_lng},{origin_lat};{dest_lng},{dest_lat}"
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout_seconds, transport=self._transport
            ) as client:
                resp = await client.get(url, params={"overview": "false"})
        except httpx.TimeoutException as exc:
            raise ProviderError("OSRM_TIMEOUT", f"OSRM timed out: {exc}", retryable=True) from exc
        except httpx.HTTPError as exc:
            raise ProviderError("OSRM_NETWORK", f"OSRM network error: {exc}", retryable=True) from exc

        if resp.status_code >= 400:
            raise ProviderError(
                "OSRM_HTTP_ERROR",
                f"OSRM returned HTTP {resp.status_code}",
                retryable=resp.status_code >= 500 or resp.status_code == 429,
            )

        try:
            payload = resp.json()
            if payload.get("code") != "Ok":
                raise ValueError(f"OSRM code={payload.get('code')}")
            route = payload["routes"][0]
            meters = float(route["distance"])
            duration_secs = float(route.get("duration", 0.0))
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise ProviderError("OSRM_BAD_PAYLOAD", f"Invalid OSRM response: {exc}", retryable=True) from exc

        return RouteEstimate(
            distance_km=_quantize_km(meters / 1000.0),
            duration_mins=max(1, math.ceil(duration_secs / 60.0)) if duration_secs > 0 else None,
            provider="osrm",
        )


class FallbackRoutingProvider:
    """Wraps a live RoutingProvider and falls back to offline Haversine on any timeout/outage."""

    def __init__(
        self,
        primary: RoutingProvider,
        fallback: RoutingProvider | None = None,
    ) -> None:
        self._primary = primary
        self._fallback = fallback or HaversineRoutingProvider()

    async def compute_route(
        self,
        *,
        origin_lat: float,
        origin_lng: float,
        dest_lat: float,
        dest_lng: float,
    ) -> RouteEstimate:
        try:
            return await self._primary.compute_route(
                origin_lat=origin_lat,
                origin_lng=origin_lng,
                dest_lat=dest_lat,
                dest_lng=dest_lng,
            )
        except ProviderError as exc:
            logger.warning("Routing provider failed (%s); falling back to haversine: %s", exc.code, exc.message)
            return await self._fallback.compute_route(
                origin_lat=origin_lat,
                origin_lng=origin_lng,
                dest_lat=dest_lat,
                dest_lng=dest_lng,
            )