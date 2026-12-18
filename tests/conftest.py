import hashlib
import hmac
import json
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from alembic import command
from app.core.config import settings
from app.core.database import Base, get_db
from app.core.security import create_access_token, hash_password
from app.domain.geo import ist_today
from app.main import app as fastapi_app
from app.models import (
    CustomerAddress,
    DeliveryPartnerProfile,
    FoodCategory,
    Kitchen,
    KitchenApplication,
    KitchenApplicationStatus,
    Locality,
    MenuItem,
    PlatformConfig,
    User,
    UserDeviceToken,
    UserRole,
)
from app.workers import tasks as worker_tasks


def _test_urls() -> tuple[str, str, str]:
    base_url = make_url(settings.database_url)
    test_db_name = f"{base_url.database}_test"
    admin_url = base_url.set(database="postgres").render_as_string(hide_password=False)
    test_url = base_url.set(database=test_db_name).render_as_string(hide_password=False)
    return admin_url, test_url, test_db_name


ADMIN_DB_URL, TEST_DB_URL, TEST_DB_NAME = _test_urls()

test_engine = create_async_engine(TEST_DB_URL, poolclass=NullPool, echo=False)
TestSessionLocal = async_sessionmaker(test_engine, expire_on_commit=False)


class FakeArqPool:
    """In-memory arq stand-in that captures enqueued jobs and runs immediate jobs on demand."""

    def __init__(self) -> None:
        self.jobs: list[dict] = []

    async def enqueue_job(self, func_name: str, *args, _defer_by=None, **kwargs):
        job = {"func": func_name, "args": args, "defer_by": _defer_by, "ran": False}
        self.jobs.append(job)
        return job

    async def run_immediate(self) -> list[str]:
        """Run all un-deferred jobs (e.g., process_refund, deliver_push_notification) until drained."""
        results: list[str] = []
        fn_map = {fn.__name__: fn for fn in worker_tasks.WorkerSettings.functions}
        while True:
            pending = [j for j in self.jobs if not j["ran"] and j["defer_by"] is None]
            if not pending:
                break
            for job in pending:
                job["ran"] = True
                res = await fn_map[job["func"]]({"redis": self}, *job["args"])
                results.append(res)
        return results


class FakeRedisPipeline:
    """Minimal async Redis pipeline supporting ZSET sliding-window rate-limit commands."""

    def __init__(self, store: "FakeRedis") -> None:
        self._store = store
        self._ops: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def zremrangebyscore(self, key: str, min_score: int | float, max_score: int | float) -> "FakeRedisPipeline":
        self._ops.append(("zremrangebyscore", (key, min_score, max_score), {}))
        return self

    def zadd(self, key: str, mapping: dict[str, int | float]) -> "FakeRedisPipeline":
        self._ops.append(("zadd", (key, mapping), {}))
        return self

    def zcard(self, key: str) -> "FakeRedisPipeline":
        self._ops.append(("zcard", (key,), {}))
        return self

    def zrange(self, key: str, start: int, end: int, *, withscores: bool = False) -> "FakeRedisPipeline":
        self._ops.append(("zrange", (key, start, end), {"withscores": withscores}))
        return self

    def pexpire(self, key: str, ms: int) -> "FakeRedisPipeline":
        self._ops.append(("pexpire", (key, ms), {}))
        return self

    async def execute(self) -> list[Any]:
        results = [getattr(self._store, f"_sync_{name}")(*args, **kwargs) for name, args, kwargs in self._ops]
        self._ops.clear()
        return results


class FakeRedis:
    """In-memory async Redis stand-in for deterministic rate-limit and health checks."""

    def __init__(self) -> None:
        self._zsets: dict[str, dict[str, float]] = {}

    def pipeline(self) -> FakeRedisPipeline:
        return FakeRedisPipeline(self)

    def _sync_zremrangebyscore(self, key: str, min_score: int | float, max_score: int | float) -> int:
        zset = self._zsets.get(key)
        if not zset:
            return 0
        to_remove = [m for m, s in zset.items() if min_score <= s <= max_score]
        for m in to_remove:
            del zset[m]
        return len(to_remove)

    def _sync_zadd(self, key: str, mapping: dict[str, int | float]) -> int:
        zset = self._zsets.setdefault(key, {})
        added = 0
        for member, score in mapping.items():
            if member not in zset:
                added += 1
            zset[member] = float(score)
        return added

    def _sync_zcard(self, key: str) -> int:
        return len(self._zsets.get(key, {}))

    def _sync_zrange(self, key: str, start: int, end: int, *, withscores: bool = False) -> list[Any]:
        zset = self._zsets.get(key, {})
        ordered = sorted(zset.items(), key=lambda item: (item[1], item[0]))
        stop = None if end == -1 else end + 1
        sliced = ordered[start:stop]
        if withscores:
            return sliced
        return [member for member, _ in sliced]

    def _sync_pexpire(self, key: str, ms: int) -> bool:
        return key in self._zsets

    async def zrem(self, key: str, *members: str) -> int:
        zset = self._zsets.get(key)
        if not zset:
            return 0
        removed = 0
        for member in members:
            if member in zset:
                del zset[member]
                removed += 1
        return removed

    async def ping(self) -> bool:
        return True


def sign_upi_webhook(payload: dict, *, secret: str | None = None) -> tuple[bytes, dict[str, str]]:
    raw = json.dumps(payload).encode("utf-8")
    sig = hmac.new(
        (secret or settings.upi_webhook_secret).encode("utf-8"),
        raw,
        hashlib.sha256,
    ).hexdigest()
    return raw, {"Content-Type": "application/json", "X-Webhook-Signature": sig}


def _run_alembic_upgrade(connection) -> None:
    alembic_cfg = Config("alembic.ini")
    alembic_cfg.attributes["connection"] = connection
    command.upgrade(alembic_cfg, "head")


@pytest.fixture(scope="session", autouse=True)
async def prepare_test_database():
    admin_engine = create_async_engine(ADMIN_DB_URL, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    async with admin_engine.connect() as conn:
        exists = (
            await conn.execute(text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": TEST_DB_NAME})
        ).scalar_one_or_none()
        if not exists:
            await conn.execute(text(f'CREATE DATABASE "{TEST_DB_NAME}"'))
    await admin_engine.dispose()

    async with test_engine.begin() as conn:
        await conn.execute(text("DROP SCHEMA public CASCADE"))
        await conn.execute(text("CREATE SCHEMA public"))
        await conn.run_sync(_run_alembic_upgrade)
    yield
    await test_engine.dispose()


@pytest.fixture(autouse=True)
async def clean_tables(monkeypatch):
    monkeypatch.setattr(worker_tasks, "AsyncSessionLocal", TestSessionLocal)

    table_names = ", ".join(f'"{t.name}"' for t in reversed(Base.metadata.sorted_tables))
    async with test_engine.begin() as conn:
        await conn.execute(text(f"TRUNCATE TABLE {table_names} RESTART IDENTITY CASCADE"))
    yield


@pytest.fixture
def fake_arq() -> FakeArqPool:
    return FakeArqPool()


@pytest.fixture
def fake_redis() -> FakeRedis:
    return FakeRedis()


@pytest.fixture
async def db_session() -> AsyncGenerator[AsyncSession, None]:
    async with TestSessionLocal() as session:
        yield session


@pytest.fixture
async def client(fake_arq: FakeArqPool, fake_redis: FakeRedis) -> AsyncGenerator[httpx.AsyncClient, None]:
    async def _override_get_db():
        async with TestSessionLocal() as session:
            yield session

    fastapi_app.dependency_overrides[get_db] = _override_get_db
    fastapi_app.state.arq = fake_arq
    fastapi_app.state.redis = fake_redis

    transport = httpx.ASGITransport(app=fastapi_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test/api/v1") as ac:
        yield ac

    fastapi_app.dependency_overrides.clear()


@pytest.fixture
async def seed_base(db_session: AsyncSession) -> dict:
    """Fresh baseline actors, Indiranagar locality, approved kitchen, menu item, and online partner."""
    cfg = PlatformConfig(key="default")
    db_session.add(cfg)

    locality = Locality(
        city="Bengaluru",
        name="Indiranagar",
        center_lat=Decimal("12.978400"),
        center_lng=Decimal("77.640800"),
        service_radius_km=Decimal("4.00"),
        base_delivery_fee=Decimal("25.00"),
        per_km_delivery_fee=Decimal("8.00"),
    )
    db_session.add(locality)
    await db_session.flush()

    admin = User(
        role=UserRole.ADMIN,
        full_name="Platform Admin",
        phone="9000000001",
        email="admin@test.local",
        password_hash=hash_password("AdminPass123!"),
    )
    support = User(
        role=UserRole.SUPPORT,
        full_name="Kavitha Support",
        phone="9000000002",
        email="support@test.local",
        password_hash=hash_password("Support123!"),
    )
    customer = User(
        role=UserRole.CUSTOMER,
        full_name="Ananya Deshmukh",
        phone="9845023190",
        email="ananya@test.local",
        password_hash=hash_password("Customer123!"),
    )
    owner = User(
        role=UserRole.KITCHEN,
        full_name="Meenakshi Iyer",
        phone="9880144512",
        email="meenakshi@test.local",
        password_hash=hash_password("Kitchen123!"),
    )
    partner = User(
        role=UserRole.DELIVERY,
        full_name="Vikram Nair",
        phone="9741288320",
        email="vikram@test.local",
        password_hash=hash_password("Delivery123!"),
    )
    db_session.add_all([admin, support, customer, owner, partner])
    await db_session.flush()

    address = CustomerAddress(
        user_id=customer.id,
        label="Home",
        line1="Flat 302, Green Terrace, 12th Main",
        landmark="Near CMH Road",
        area="Indiranagar",
        city="Bengaluru",
        pincode="560038",
        latitude=Decimal("12.978400"),
        longitude=Decimal("77.640800"),
        is_default=True,
    )
    kitchen = Kitchen(
        owner_id=owner.id,
        locality_id=locality.id,
        name="Meenakshi's Dakshin Rasoi",
        owner_bio="Traditional South Indian homestyle meals.",
        cuisines=["South Indian", "Homestyle Thali"],
        specialty="Traditional Sambar & Ghee Dosas",
        address="14, 10th Cross, HAL 2nd Stage",
        area="Indiranagar",
        city="Bengaluru",
        latitude=Decimal("12.975600"),
        longitude=Decimal("77.638200"),
        application_status=KitchenApplicationStatus.APPROVED,
        is_active=True,
        is_open=True,
        operating_days=["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        operating_hours="12:00 AM - 11:59 PM",
        daily_capacity=30,
        fssai_number="DEMO-FSSAI-21226009001421",
        fssai_category="Registration",
        fssai_valid_until=ist_today() + timedelta(days=365),
        rating_avg=Decimal("4.90"),
        review_count=10,
    )
    dp_profile = DeliveryPartnerProfile(
        user_id=partner.id,
        vehicle_type="Electric Scooter",
        vehicle_number="KA-03-EV-4821",
        is_online=True,
        current_lat=Decimal("12.977000"),
        current_lng=Decimal("77.639500"),
    )
    db_session.add_all([address, kitchen, dp_profile])
    await db_session.flush()

    app_rec = KitchenApplication(
        kitchen_id=kitchen.id,
        status=KitchenApplicationStatus.APPROVED,
        decided_at=datetime.now(UTC),
    )
    item = MenuItem(
        kitchen_id=kitchen.id,
        name="Dakshin Homestyle South Indian Meal",
        description="Steamed ponni rice, drumstick sambar, rasam, poriyal & curd.",
        price=Decimal("165.00"),
        category=FoodCategory.LUNCH,
        cuisine="South Indian",
        is_veg=True,
        prep_time_mins=20,
    )
    db_session.add_all([app_rec, item])

    for u in (admin, support, customer, owner, partner):
        db_session.add(
            UserDeviceToken(
                user_id=u.id,
                platform="android",
                token=f"DEV_TOKEN_{u.phone}",
                is_active=True,
            )
        )

    await db_session.commit()

    def auth_hdr(u: User) -> dict[str, str]:
        return {"Authorization": f"Bearer {create_access_token(u.id, u.role)}"}

    return {
        "admin": admin,
        "support": support,
        "customer": customer,
        "owner": owner,
        "partner": partner,
        "locality": locality,
        "address": address,
        "kitchen": kitchen,
        "menu_item": item,
        "admin_h": auth_hdr(admin),
        "support_h": auth_hdr(support),
        "cust_h": auth_hdr(customer),
        "kit_h": auth_hdr(owner),
        "dp_h": auth_hdr(partner),
    }