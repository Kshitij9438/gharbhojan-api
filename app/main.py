import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager

from arq import create_pool
from arq.connections import RedisSettings
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1 import (
    admin,
    auth,
    customer,
    delivery,
    kitchen,
    ledger,
    notifications,
    orders,
    subscriptions,
    support,
    trust,
    uploads,
    webhooks,
)
from app.core.config import Settings, settings
from app.core.database import engine, get_db
from app.core.logging import configure_logging, request_id_ctx, sanitize_request_id
from app.core.rate_limit import evaluate_rate_limit, extract_client_ip
from app.domain.order_machine import DomainRuleError

logger = logging.getLogger("gharbhojan.http")


def create_app(cfg: Settings | None = None) -> FastAPI:
    active_cfg = cfg or settings
    configure_logging(level=active_cfg.log_level, log_format=active_cfg.log_format)

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        application.state.redis = Redis.from_url(active_cfg.redis_url, decode_responses=True)
        application.state.arq = await create_pool(RedisSettings.from_dsn(active_cfg.redis_url))
        yield
        await application.state.arq.aclose()
        await application.state.redis.aclose()
        await engine.dispose()

    docs_url = "/docs" if active_cfg.docs_enabled else None
    redoc_url = "/redoc" if active_cfg.docs_enabled else None
    openapi_url = "/openapi.json" if active_cfg.docs_enabled else None

    application = FastAPI(
        title="GharBhojan API",
        version="0.3.0",
        lifespan=lifespan,
        docs_url=docs_url,
        redoc_url=redoc_url,
        openapi_url=openapi_url,
    )

    @application.middleware("http")
    async def perimeter_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        req_id = sanitize_request_id(request.headers.get("x-request-id"))
        token = request_id_ctx.set(req_id)
        start = time.perf_counter()
        client_ip = extract_client_ip(request, trust_proxy_headers=active_cfg.trust_proxy_headers)

        try:
            rate_result = await evaluate_rate_limit(request, cfg=active_cfg)
            if rate_result is not None and not rate_result.allowed:
                response: Response = JSONResponse(
                    status_code=429,
                    content={
                        "code": "RATE_LIMIT_EXCEEDED",
                        "detail": "Too many requests. Please retry later.",
                    },
                    headers={
                        "Retry-After": str(rate_result.retry_after),
                        "X-RateLimit-Limit": str(rate_result.limit),
                        "X-RateLimit-Remaining": "0",
                    },
                )
            else:
                response = await call_next(request)
                if rate_result is not None:
                    response.headers["X-RateLimit-Limit"] = str(rate_result.limit)
                    response.headers["X-RateLimit-Remaining"] = str(rate_result.remaining)

            response.headers["X-Request-ID"] = req_id
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["Referrer-Policy"] = "no-referrer"

            duration_ms = round((time.perf_counter() - start) * 1000, 2)
            logger.info(
                "http_request",
                extra={
                    "method": request.method,
                    "path": request.url.path,
                    "status_code": response.status_code,
                    "duration_ms": duration_ms,
                    "client_ip": client_ip,
                    "idempotency_replayed": response.headers.get("x-idempotency-replayed") == "true",
                },
            )
            return response
        except Exception:
            duration_ms = round((time.perf_counter() - start) * 1000, 2)
            logger.exception(
                "http_request_error",
                extra={
                    "method": request.method,
                    "path": request.url.path,
                    "status_code": 500,
                    "duration_ms": duration_ms,
                    "client_ip": client_ip,
                },
            )
            raise
        finally:
            request_id_ctx.reset(token)

    application.add_middleware(
        CORSMiddleware,
        allow_origins=active_cfg.cors_origins_list,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "Idempotency-Key",
            "X-Request-ID",
            "X-Webhook-Signature",
            "X-Razorpay-Signature",
        ],
        expose_headers=[
            "X-Request-ID",
            "X-Idempotency-Replayed",
            "X-RateLimit-Limit",
            "X-RateLimit-Remaining",
            "Retry-After",
        ],
    )

    @application.exception_handler(DomainRuleError)
    async def domain_rule_handler(_: Request, exc: DomainRuleError):
        return JSONResponse(status_code=exc.status_code, content={"code": exc.code, "detail": exc.message})

    application.include_router(auth.router, prefix="/api/v1")
    application.include_router(admin.router, prefix="/api/v1")
    application.include_router(kitchen.router, prefix="/api/v1")
    application.include_router(customer.router, prefix="/api/v1")
    application.include_router(orders.router, prefix="/api/v1")
    application.include_router(webhooks.router, prefix="/api/v1")
    application.include_router(delivery.router, prefix="/api/v1")
    application.include_router(support.router, prefix="/api/v1")
    application.include_router(subscriptions.router, prefix="/api/v1")
    application.include_router(trust.router, prefix="/api/v1")
    application.include_router(ledger.router, prefix="/api/v1")
    application.include_router(notifications.router, prefix="/api/v1")
    application.include_router(uploads.router, prefix="/api/v1")

    @application.get("/health")
    async def health(request: Request, db: AsyncSession = Depends(get_db)):
        try:
            db_ok = (await db.execute(text("SELECT 1"))).scalar_one() == 1
            redis_ok = await request.app.state.redis.ping()
        except Exception as exc:
            logger.exception("health_check_failed")
            raise HTTPException(status_code=503, detail="Dependency check failed") from exc

        return {"status": "ok", "postgres": db_ok, "redis": redis_ok}

    return application


app = create_app()