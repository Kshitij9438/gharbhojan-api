import logging
import math
import time
import uuid
from dataclasses import dataclass
from typing import Any

import jwt
from fastapi import Request

from app.core.config import Settings, settings

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class RateLimitRule:
    bucket: str
    limit: int
    window_seconds: int = 60
    key_by_user: bool = False


@dataclass(slots=True)
class RateLimitResult:
    allowed: bool
    limit: int
    remaining: int
    retry_after: int


def match_rate_limit_rule(method: str, path: str, cfg: Settings) -> RateLimitRule | None:
    """Match protected perimeter endpoints to their sliding-window rate-limit bucket."""
    if method.upper() != "POST":
        return None
    clean = path.rstrip("/") or "/"
    if clean in (
        "/api/v1/auth/login",
        "/api/v1/auth/register",
        "/api/v1/auth/otp/request",
        "/api/v1/auth/otp/verify",
        "/api/v1/auth/refresh",
    ):
        return RateLimitRule(
            bucket="auth",
            limit=cfg.rate_limit_auth_per_minute,
            window_seconds=60,
            key_by_user=False,
        )
    if clean in (
        "/api/v1/orders",
        "/api/v1/orders/quote",
        "/api/v1/subscriptions",
        "/api/v1/uploads/presign",
    ):
        return RateLimitRule(
            bucket="orders",
            limit=cfg.rate_limit_orders_per_minute,
            window_seconds=60,
            key_by_user=True,
        )
    if clean == "/api/v1/webhooks/upi":
        return RateLimitRule(
            bucket="webhooks",
            limit=cfg.rate_limit_webhooks_per_minute,
            window_seconds=60,
            key_by_user=False,
        )
    return None


def extract_client_ip(request: Request, *, trust_proxy_headers: bool) -> str:
    if trust_proxy_headers:
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            first = forwarded.split(",")[0].strip()
            if first:
                return first
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def extract_rate_limit_subject(request: Request, *, cfg: Settings, key_by_user: bool) -> str:
    if key_by_user:
        auth_header = request.headers.get("authorization", "")
        if auth_header.lower().startswith("bearer "):
            token = auth_header[7:].strip()
            try:
                payload = jwt.decode(token, cfg.jwt_secret, algorithms=[cfg.jwt_algorithm])
                sub = payload.get("sub")
                if isinstance(sub, str) and sub:
                    return f"user:{sub}"
            except jwt.PyJWTError:
                pass
    ip = extract_client_ip(request, trust_proxy_headers=cfg.trust_proxy_headers)
    return f"ip:{ip}"


async def check_sliding_window(
    redis_client: Any,
    *,
    key: str,
    limit: int,
    window_seconds: int = 60,
    now_ms: int | None = None,
) -> RateLimitResult:
    """Sliding-window rate limiter backed by a Redis sorted set (ZSET)."""
    now = now_ms if now_ms is not None else int(time.time() * 1000)
    window_ms = window_seconds * 1000
    window_start = now - window_ms
    member = f"{now}:{uuid.uuid4().hex[:12]}"

    pipe = redis_client.pipeline()
    pipe.zremrangebyscore(key, 0, window_start)
    pipe.zadd(key, {member: now})
    pipe.zcard(key)
    pipe.zrange(key, 0, 0, withscores=True)
    pipe.pexpire(key, window_ms)
    _, _, count, oldest, _ = await pipe.execute()

    count_int = int(count)
    if count_int > limit:
        await redis_client.zrem(key, member)
        if oldest:
            oldest_ms = int(oldest[0][1])
            retry_ms = max(1000, (oldest_ms + window_ms) - now)
            retry_after = math.ceil(retry_ms / 1000)
        else:
            retry_after = window_seconds
        return RateLimitResult(allowed=False, limit=limit, remaining=0, retry_after=retry_after)

    return RateLimitResult(
        allowed=True,
        limit=limit,
        remaining=max(0, limit - count_int),
        retry_after=0,
    )


async def evaluate_rate_limit(request: Request, cfg: Settings | None = None) -> RateLimitResult | None:
    """Evaluate perimeter rate limit for the request; fails open on transient Redis outages."""
    active_cfg = cfg or settings
    if not active_cfg.rate_limit_enabled:
        return None

    rule = match_rate_limit_rule(request.method, request.url.path, active_cfg)
    if rule is None:
        return None

    redis_client = getattr(request.app.state, "redis", None)
    if redis_client is None:
        return None

    subject = extract_rate_limit_subject(request, cfg=active_cfg, key_by_user=rule.key_by_user)
    redis_key = f"rl:{rule.bucket}:{subject}"

    try:
        return await check_sliding_window(
            redis_client,
            key=redis_key,
            limit=rule.limit,
            window_seconds=rule.window_seconds,
        )
    except Exception as exc:
        logger.warning(
            "Rate limiter Redis error; failing open: %s",
            exc,
            extra={"bucket": rule.bucket, "error_code": type(exc).__name__},
        )
        return None