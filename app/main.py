from contextlib import asynccontextmanager

from arq import create_pool
from arq.connections import RedisSettings
from fastapi import Depends, FastAPI, HTTPException, Request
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
from app.core.config import settings
from app.core.database import engine, get_db
from app.domain.order_machine import DomainRuleError


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.redis = Redis.from_url(settings.redis_url, decode_responses=True)
    app.state.arq = await create_pool(RedisSettings.from_dsn(settings.redis_url))
    yield
    await app.state.arq.aclose()
    await app.state.redis.aclose()
    await engine.dispose()


app = FastAPI(title="GharBhojan API", version="0.2.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:8081", "http://localhost:19006", "http://localhost:3000"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(DomainRuleError)
async def domain_rule_handler(_: Request, exc: DomainRuleError):
    return JSONResponse(status_code=exc.status_code, content={"code": exc.code, "detail": exc.message})


app.include_router(auth.router, prefix="/api/v1")
app.include_router(admin.router, prefix="/api/v1")
app.include_router(kitchen.router, prefix="/api/v1")
app.include_router(customer.router, prefix="/api/v1")
app.include_router(orders.router, prefix="/api/v1")
app.include_router(webhooks.router, prefix="/api/v1")
app.include_router(delivery.router, prefix="/api/v1")
app.include_router(support.router, prefix="/api/v1")
app.include_router(subscriptions.router, prefix="/api/v1")
app.include_router(trust.router, prefix="/api/v1")
app.include_router(ledger.router, prefix="/api/v1")
app.include_router(notifications.router, prefix="/api/v1")
app.include_router(uploads.router, prefix="/api/v1")


@app.get("/health")
async def health(request: Request, db: AsyncSession = Depends(get_db)):
    try:
        db_ok = (await db.execute(text("SELECT 1"))).scalar_one() == 1
        redis_ok = await request.app.state.redis.ping()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Dependency check failed: {exc}") from exc

    return {"status": "ok", "postgres": db_ok, "redis": redis_ok}