# WORKFLOWS.md — Dev, Testing, Debugging & Deployment Pipelines

> **Scope:** Repeatable engineering runbooks for local development, schema migrations, integration testing, incident debugging, CI/CD, and release deployment for `gharbhojan-api`.
> **Prerequisites:** Python `3.12+`, `uv`, Docker + Docker Compose, and Git.

---

## 1. Local Development Setup

### First-Time Bootstrap

```bash
# 1. Clone and enter repository
git clone [https://github.com/Kshitij9438/gharbhojan-api.git](https://github.com/Kshitij9438/gharbhojan-api.git)
cd gharbhojan-api

# 2. Configure environment variables
cp .env.example .env
# Edit .env: set strong JWT_SECRET (>=32 chars) and UPI_WEBHOOK_SECRET (>=16 chars)

# 3. Install dependencies into .venv via uv
uv sync

# 4. Start PostgreSQL 16 and Redis 7
docker compose up -d
docker compose ps  # Wait until both services report "healthy"

# 5. Apply all Alembic migrations
uv run alembic upgrade head

# 6. Seed local pilot data (Indiranagar locality, demo accounts, approved kitchen)
uv run python -m scripts.seed_dev
```

### Daily Development Loop

Run the API server and `arq` background worker in separate terminals:

```bash
# Terminal 1 — FastAPI API server (http://localhost:8000, Swagger at /docs)
uv run uvicorn app.main:app --reload --host 0.0.0.0 --port 8000

# Terminal 2 — arq background worker + 1-minute overdue/outbox cron
uv run arq app.workers.tasks.WorkerSettings
```

Verify PostgreSQL and Redis connectivity:

```bash
curl -s http://localhost:8000/health
# Expected: {"status":"ok","postgres":true,"redis":true}
```

---

## 2. Database Migration Workflow (Alembic)

Every schema or data change must ship as a reversible Alembic revision in a strict linear chain.

### Creating & Verifying a New Migration

```bash
# 1. Inspect current head before branching a revision
uv run alembic heads
uv run alembic current

# 2. Generate migration (autogenerate for schema changes, or empty for data/index migrations)
uv run alembic revision --autogenerate -m "patch12_short_descriptive_slug"
# Review the generated file carefully: check constraint names, partial indexes, server_defaults, and downgrade()

# 3. Apply upgrade
uv run alembic upgrade head

# 4. Mandatory rollback round-trip check before committing
uv run alembic downgrade -1 && uv run alembic upgrade head
```

### Migration Safety Rules

- Never modify an already-pushed migration file once shared or deployed.
- Always specify explicit constraint names (`fk_...`, `uq_...`, `ck_...`, `ix_...`) so `downgrade()` works deterministically across PostgreSQL instances.
- Always supply `server_default` when adding `NOT NULL` columns to populated tables.
- Never backfill synthetic compliance dates (e.g., FSSAI expiry); flag missing compliance records in `audit_logs` instead.

---

## 3. Testing & Quality Gate Workflow

The integration suite runs against a dedicated PostgreSQL test database (`<DB_NAME>_test`, e.g., `gharbhojan_test`) initialized from scratch via `alembic upgrade head` at session start and truncated cleanly between tests. Background jobs are captured and executed deterministically via `FakeArqPool`.

### Running Tests

```bash
# Full integration test suite (must be 100% green before any commit/PR)
uv run pytest -v

# Targeted test file
uv run pytest -v tests/test_patch11_refund_caps_slots_pause_and_suspension.py

# Single test case with print output and short tracebacks
uv run pytest -vv -s --tb=short -k "test_customer_fault_undeliverable"

# Stop on first failure during active debugging
uv run pytest -x --tb=short
```

### Mandatory Pre-Commit Verification Sequence

```bash
# 1. Static & security gates
uv run ruff check .
uv run mypy app
uv run bandit -r app -ll
uv run pip-audit

# 2. Verify migration reversibility
uv run alembic downgrade -1 && uv run alembic upgrade head

# 3. Run full integration suite
uv run pytest -v

# 4. Inspect clean diff before committing
git status
git diff --stat
```

---

## 4. Debugging & Operational Troubleshooting

### 4.1 Testing HMAC-Signed UPI Webhooks Locally

```bash
# Generate payload + HMAC-SHA256 signature using UPI_WEBHOOK_SECRET from .env
python3 - <<'EOF'
import hashlib, hmac, json, os
secret = os.environ.get("UPI_WEBHOOK_SECRET", "replace-with-16-plus-char-hmac-secret")
body = json.dumps({"provider_reference": "UPI_DEV_REPLACE", "status": "succeeded", "amount": "195.00"})
sig = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
print("Body:", body)
print("X-Webhook-Signature:", sig)
EOF
```

### 4.2 Inspecting Stuck Outbox Items (Refunds & Push Notifications)

```bash
docker exec -it gharbhojan-postgres psql -U gharbhojan -d gharbhojan -c "
SELECT id, status, amount, attempt_count, next_retry_at, created_at
FROM refunds
WHERE status = 'initiated'
ORDER BY created_at ASC;
"

docker exec -it gharbhojan-postgres psql -U gharbhojan -d gharbhojan -c "
SELECT id, category, delivery_status, attempt_count, failure_reason, created_at
FROM notifications
WHERE delivery_status IN ('queued', 'failed')
ORDER BY created_at DESC LIMIT 20;
"
```

### 4.3 Manually Triggering the Safety-Net / Outbox Sweep

```bash
uv run python -c "
import asyncio
from app.workers.tasks import sweep_overdue_timers
print(asyncio.run(sweep_overdue_timers({})))
"
```

### 4.4 Diagnosing Common Local Failures

| Symptom | Root Cause | Fix |
| :--- | :--- | :--- |
| `503` on `GET /health` | Postgres or Redis container stopped | Run `docker compose up -d` and check `docker compose logs`. |
| `MissingGreenlet` in async tests | Accessing an attribute on an ORM instance after `db_session.expire_all()` | Capture scalar IDs before `expire_all()` or reload via `await db.execute(select(...))`. |
| `401 Invalid webhook HMAC signature` | Signed parsed dict instead of exact raw JSON bytes | Sign the exact raw request bytes sent over the wire (`raw_body`). |
| `409` on `accept_offer` | Partner already has an active delivery (`uq_delivery_assignments_active_partner`) or order already assigned | Inspect `delivery_assignments WHERE delivered_at IS NULL AND failed_at IS NULL`. |
| `422` on `PATCH` endpoints | Explicit `null` sent for a non-nullable field, or `reason` shorter than `min_length` | Omit unchanged optional fields instead of passing `null`; ensure `reason` meets minimum length. |
| Subscription meal not auto-dispatched | Current IST time outside `[slot_time - lead_minutes, slot_time + 60m]`, kitchen closed, or FSSAI expired | Check `GET /admin/kitchens/compliance-review`, kitchen `is_open` / `operating_hours`, and `ist_now()`. |

---

## 5. Git & Pull Request Workflow

### Branching & Commit Convention

- **Branches:** `main` is always releasable. Create short-lived feature/fix branches (`feat/<topic>`, `fix/<topic>`, `chore/<topic>`, `docs/<topic>`).
- **Commits:** Follow Conventional Commits (`feat:`, `fix:`, `refactor:`, `test:`, `docs:`, `chore:`) with a concise imperative summary describing *what* changed and *why*.
- **Atomic Commits:** Keep schema migrations, domain changes, and their corresponding regression tests in the same commit or tightly linked PR so `main` never breaks `pytest` or `alembic`.

### Pre-Merge Checklist

1. All automated tests pass against real PostgreSQL (`uv run pytest -v`).
2. Static & security checks (`ruff`, `mypy`, `bandit`, `pip-audit`) report zero issues.
3. Alembic upgrade and downgrade round-trip cleanly.
4. No secrets, `.env` files, or unredacted PII in code, logs, or API responses.
5. `DECISIONS.md` updated if a new architectural decision or `OQ-*` default changed.
6. `MEMORY.md` updated if endpoints, models, stubs, or test counts changed materially.

---

## 6. CI/CD & Deployment Pipeline

### Continuous Integration (Every Push & PR)

Implemented in `.github/workflows/ci.yml`:

1. **Services:** Spin up `postgres:16-alpine` and `redis:7-alpine` with healthchecks.
2. **Environment:** Install Python `3.12` and dependencies via `uv sync`.
3. **Static & Security Gates:**
   - Lint: `uv run ruff check .`
   - Type checking: `uv run mypy app`
   - Security scan (SAST): `uv run bandit -r app -ll`
   - Dependency audit (SCA): `uv run pip-audit`
4. **Migration Gate:**
   - `uv run alembic upgrade head`
   - `uv run alembic downgrade -1`
   - `uv run alembic upgrade head`
5. **Integration Test Gate:**
   - `uv run pytest -v` (100% pass required; zero skipped P0 tests).

### Staging & Production Deployment Sequence

1. **Pre-Deploy Verification:**
   - Confirm production secrets are provisioned via secret manager (never `.env` in image): `DATABASE_URL`, `REDIS_URL`, `JWT_SECRET`, `UPI_WEBHOOK_SECRET`, and live provider credentials.
   - Verify automated PostgreSQL backup / Point-in-Time Recovery (PITR) snapshot exists before running migrations.
2. **Database Migration Step (Run Once Before Rolling App):**
   - Execute `uv run alembic upgrade head` as a one-off release job.
   - Use expand-and-contract migrations for breaking column removals so old containers remain healthy during rolling restarts.
3. **Service Rollout:**
   - Deploy API container (`uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 2` or Gunicorn + Uvicorn workers).
   - Deploy Worker container (`arq app.workers.tasks.WorkerSettings` — single active cron runner or distributed lock on cron).
4. **Post-Deploy Smoke Checks:**
   - `GET /health` returns `200` with `postgres: true` and `redis: true`.
   - Verify worker heartbeat and zero error spikes in Sentry / structured logs.
   - Verify `GET /api/v1/admin/dashboard` and `GET /api/v1/customer/kitchens` respond within `NFR-001` / `NFR-002` latency targets.
5. **Rollback Plan:**
   - Roll back API and Worker container images to the previous release tag.
   - Only run `alembic downgrade -1` if the migration was strictly additive and confirmed safe without data loss; otherwise roll forward with a hotfix migration.