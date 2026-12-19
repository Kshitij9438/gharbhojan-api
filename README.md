# GharBhojan API

Backend service for **GharBhojan** (`v0.3.0`), a hyperlocal home-kitchen marketplace connecting customers with verified independent home cooks, managed delivery partners, and platform operations.

Built with **FastAPI**, **PostgreSQL 16 (SQLAlchemy 2.x async + Alembic)**, and **Redis 7 + arq**, designed with deterministic server-side state machines, row-level locking, earned-on-delivery ledger accounting, Postgres-as-outbox reliability, env-driven provider adapters (`ADR-009`), production perimeter hardening (`ADR-011`), and phone OTP + rotating refresh-token auth (`ADR-013`).

---

## Core Capabilities

- **Phone OTP Auth, Rotating Sessions & RBAC (`ADR-013`):**
  - Distinct JWT-authenticated surfaces for `customer`, `kitchen`, `delivery`, `support`, and `admin` roles with active-account checks on every request.
  - Passwordless phone OTP login & self-registration (`POST /api/v1/auth/otp/request`, `POST /api/v1/auth/otp/verify`) storing only HMAC-SHA256 digests (`otp_challenges`), with 30s per-phone cooldown, 5-attempt lockout, `users.phone_verified_at` stamping, and MSG91 / dev SMS adapters.
  - Rotating SHA-256 refresh tokens (`POST /api/v1/auth/refresh`, `POST /api/v1/auth/logout`) with reuse detection (revokes all user sessions on replay) and automatic revocation on admin user suspension, alongside Argon2 password login for staff accounts.
- **Production Perimeter Hardening (`ADR-011`):**
  - Durable Postgres-backed `Idempotency-Key` support on `POST /api/v1/orders` and `POST /api/v1/subscriptions` (replays original `201` with `X-Idempotency-Replayed: true`; rejects payload mismatches with `409`; auto-purges expired keys via cron).
  - Redis `ZSET` sliding-window rate limiting on auth (login, register, OTP request/verify, refresh), order/subscription creation, and webhook endpoints (`429` + `Retry-After` / `X-RateLimit-*` headers; fails open on transient Redis outages).
  - Env-driven `CORS_ORIGINS` (blocks wildcard `*` in `production`), automatic `/docs` / `/redoc` / `/openapi.json` disablement in `production`, baseline security headers (`X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`), and structured JSON logging with `X-Request-ID`.
- **Kitchen Onboarding & FSSAI Compliance:** Draft → submit → document verification → approval workflow with 4 mandatory verification documents, presigned uploads (`POST /api/v1/uploads/presign`), audited document access with short-lived signed `download_url`, FSSAI expiry enforcement across discovery/checkout/kitchen transitions/dispatch, an admin compliance review queue, and automatic cancellation/refund of pre-pickup orders on kitchen suspension.
- **Location-First Discovery & Routed Checkout:** Fast offline Haversine radius discovery, road-routed checkout quotes and orders (`Google Routes API` / `OSRM` with automatic 2-second Haversine fallback), IST `service_date` daily capacity limits counting both active orders and undispatched subscription meals (`FR-017`), operating day/hour and taxonomy/clock-validated meal-slot enforcement, single-kitchen carts, and immutable order/item snapshots.
- **Authoritative Order & Payment Lifecycle:**
  - Server-enforced 2-minute kitchen acceptance window and 5-minute payment window.
  - Hard payment-before-preparation gate (UPI webhook verification or eligible COD selection).
  - Configurable COD safeguards (max order value, prepaid first order, suspension after failed COD deliveries).
  - Provider-verified (`X-Webhook-Signature` / `X-Razorpay-Signature`), idempotent UPI webhook handler with automatic refunds for late or conflicting payments, plus payment-level and per-target refund caps across every refund path.
- **Daily & Monthly Meal Subscriptions:** Supports `full_plan` (upfront) and `per_meal` billing, plan creation/editing/soft-deactivation (`FR-052`), eligible weekday scheduling, bounded pause (`max_subscription_pause_days`) with empty-pause protection, expiry auto-cancel/refund, and forward date extension on resume, immediate meal-skip refunds, pro-rata cancellation refunds, configurable auto-confirm vs. manual acceptance, `is_open`-gated manual dispatch, preference-respecting upcoming-meal reminders (`FR-056`), and slot-windowed auto-dispatch.
- **Managed Delivery Dispatch, Live Tracking & Reliability:** Nearest online idle partner selection with post-commit timer enqueueing, offer expiration & retry loop, admin escalation and manual assignment, live rider GPS pings (`POST /api/v1/delivery/location`) and active-delivery tracking/ETA (`GET /api/v1/orders/{id}/tracking`, `FR-063`), partial unique DB indexes preventing double-assignment and preserving reassignment history, undeliverable fault attribution, and rolling-window kitchen reliability penalties.
- **Earned-on-Delivery Kitchen Ledger:** Idempotent ledger entries separating one-time order payouts, customer meal subscriptions, manual adjustments, isolated dispute refund reversals, and kitchen platform fees—crediting kitchens only upon earned fulfilment (or explicit no-refund/customer-fault closure) so cancellations never create negative clawbacks.
- **Pluggable Provider Adapters & Outbox Recovery (`ADR-009`):** Env-driven `Protocol` adapters for Payments (`dev` / `razorpay`), Push (`dev` / `expo`), SMS OTP (`dev` / `msg91`), Object Storage (`dev` / `s3` SigV4 for Cloudflare R2, AWS S3, or MinIO), and Routing (`haversine` / `google` / `osrm`), backed by exponential-backoff worker retries, automatic dead push-token deactivation, admin alerts on failed refunds, and a 1-minute `arq` outbox sweep cron.

---

## Architecture & Project Layout

```text
gharbhojan-api/
├── .github/workflows/ci.yml  # GitHub Actions CI (ruff, mypy, bandit, pip-audit, Alembic, pytest)
├── alembic/                  # Async Alembic config and 17 sequential migrations
│   └── versions/
├── app/
│   ├── api/v1/               # 13 role-scoped REST routers
│   │   ├── admin.py          # Dashboard, config, localities, users, onboarding, FSSAI, audits
│   │   ├── auth.py           # Password & phone OTP auth, refresh/logout, profile, customer addresses
│   │   ├── customer.py       # Location-based kitchen discovery (combined capacity) and menus
│   │   ├── delivery.py       # Partner availability, live GPS ping, offers, pickup, completion, failures
│   │   ├── kitchen.py        # Onboarding application, docs, ops, profile, menu CRUD
│   │   ├── ledger.py         # Kitchen earnings summary, platform fees, adjustments, payouts
│   │   ├── notifications.py  # Device tokens and notification inbox
│   │   ├── orders.py         # Routed quotes, idempotent placement, live tracking/ETA, kitchen transitions
│   │   ├── subscriptions.py  # Plan CRUD, idempotent subscribe, per-meal pay, dispatch, pause/skip/cancel
│   │   ├── support.py        # Undeliverable attribution, dispute refunds, manual assign, force-cancel
│   │   ├── trust.py          # Completed-order reviews, support tickets, notes, audited search
│   │   ├── uploads.py        # RBAC-scoped presigned upload URLs (verification docs & photos)
│   │   └── webhooks.py       # Provider-verified UPI payment webhook (dev HMAC & Razorpay)
│   ├── core/                 # Settings, async DB, JWT/Argon2/OTP/refresh, audit, idempotency, rate_limit, logging
│   ├── domain/               # Pure business rules (capacity, order machine, geo/IST, dispatch, ledger, subs)
│   ├── integrations/         # Protocol-based provider adapters (Razorpay, Expo Push, MSG91, S3 SigV4, Google/OSRM)
│   ├── models/               # SQLAlchemy 2.x ORM models & DB constraints (incl. auth & idempotency tables)
│   ├── schemas/              # Pydantic v2 request/response contracts
│   ├── workers/tasks.py      # arq background jobs, meal reminders, backoff retries & 1-min sweep cron
│   └── main.py               # create_app() factory (v0.3.0), perimeter_middleware, CORS, /health
├── docs/                     # Governance specs (MCP audit, quality gates, 5 agent roles)
├── references/               # Verified API contracts, state machines, financial rules & SRS
├── scripts/
│   └── seed_dev.py           # Idempotent development seed data (Bengaluru / Indiranagar)
├── tests/                    # End-to-end async integration tests against real PostgreSQL (53 tests)
├── compose.yaml              # PostgreSQL 16 + Redis 7 services
└── pyproject.toml            # Python 3.12+ dependencies (incl. httpx) & tool configs managed via uv
```

---

## Order State Machine

```text
waiting_acceptance ──(customer cancel)──────────────────────────▶ cancelled
        │
        ├──(kitchen reject / 2-min timeout)─────────────────────▶ rejected
        │
        └──(kitchen accept)──▶ payment_pending ──(5-min timeout)▶ cancelled
                                      │
                             (UPI webhook / COD)
                                      ▼
                               payment_confirmed
                                      │
                               (kitchen prepare)
                                      ▼
                                  preparing
                                      │
                                (kitchen ready)
                                      ▼
                               ready_for_pickup ◀──(offer reject/expire retry)
                                      │
                               (partner accept)
                                      ▼
                               partner_assigned
                                      │
                               (partner pickup)
                                      ▼
                                  picked_up
                                 ╱         ╲
                     (delivered)             (cannot deliver)
                         ▼                         ▼
                     delivered               undeliverable
                                                   │
                                        (support fault attribution)
```

> Kitchen post-acceptance cancellations (from `payment_pending`, `payment_confirmed`, or `preparing`) transition the order to `cancelled`, record a reliability incident, and automatically queue a capped full refund if UPI was paid. Suspending a kitchen auto-cancels and refunds any pre-pickup orders while keeping packed/in-transit orders intact for ops review.

---

## Prerequisites

- **Python 3.12+**
- **[uv](https://docs.astral.sh/uv/)** package manager
- **Docker & Docker Compose** (for PostgreSQL 16 and Redis 7)

---

## Quick Start

### 1. Start PostgreSQL and Redis

```bash
docker compose up -d
```

### 2. Configure Environment Variables

```bash
cp .env.example .env
```

Update `.env` with secure local secrets (default provider flags run completely offline; see [Environment Variables](#environment-variables)).

### 3. Install Dependencies & Run Migrations

```bash
uv sync
uv run alembic upgrade head
```

### 4. Seed Development Data (Optional)

```bash
uv run python -m scripts.seed_dev
```

### 5. Run the API Server and Background Worker

In terminal 1 (FastAPI):

```bash
uv run uvicorn app.main:app --reload
```

In terminal 2 (`arq` worker + cron scheduler):

```bash
uv run arq app.workers.tasks.WorkerSettings
```

### 6. Verify Health & Interactive Docs

- **Health Check:** `GET http://localhost:8000/health` (checks PostgreSQL and Redis connectivity)
- **Swagger UI:** `http://localhost:8000/docs` (auto-disabled when `APP_ENV=production`)
- **ReDoc:** `http://localhost:8000/redoc` (auto-disabled when `APP_ENV=production`)

---

## Environment Variables

### Core Runtime

| Variable | Required | Constraint / Default | Description |
| :--- | :---: | :--- | :--- |
| `DATABASE_URL` | Yes | `postgresql+asyncpg://...` | Async PostgreSQL connection DSN |
| `REDIS_URL` | Yes | `redis://localhost:6379/0` | Redis DSN used for health checks, rate limiting, and `arq` queues |
| `JWT_SECRET` | Yes | Minimum 32 characters | Secret key for signing HS256 access tokens & HMAC OTP digests |
| `UPI_WEBHOOK_SECRET` | Yes | Minimum 16 characters | HMAC-SHA256 shared secret for dev webhook verification |
| `JWT_ALGORITHM` | No | `HS256` | JWT signing algorithm |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | No | `1440` (24 hours) | Access token lifetime in minutes |

### Perimeter Hardening (`ADR-011`)

| Variable | Default | Description |
| :--- | :--- | :--- |
| `APP_ENV` | `development` | `development`, `staging`, or `production` |
| `CORS_ORIGINS` | `http://localhost:8081,...` | Comma-separated allowed origins (`*` rejected in `production`) |
| `ENABLE_DOCS` | *(blank)* | Leave blank to auto-disable `/docs`, `/redoc`, `/openapi.json` in `production` |
| `TRUST_PROXY_HEADERS` | `false` | Set `true` behind a trusted reverse proxy to read `X-Forwarded-For` |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, or `ERROR` |
| `LOG_FORMAT` | `json` | `json` (structured single-line) or `text` |
| `RATE_LIMIT_ENABLED` | `true` | Enable Redis `ZSET` sliding-window rate limiting |
| `RATE_LIMIT_AUTH_PER_MINUTE` | `20` | Per-IP limit on `POST /auth/{login,register,otp/request,otp/verify,refresh}` (`1`–`10000`) |
| `RATE_LIMIT_ORDERS_PER_MINUTE` | `30` | Per-user limit on `POST /orders` and `/subscriptions` (`1`–`10000`) |
| `RATE_LIMIT_WEBHOOKS_PER_MINUTE` | `120` | Per-IP limit on `POST /webhooks/upi` (`1`–`10000`) |
| `IDEMPOTENCY_TTL_HOURS` | `24` | Retention window for Postgres `idempotency_keys` (`1`–`168` hours) |

### Phone OTP & Refresh Tokens (`ADR-013`)

| Variable | Default | Required When | Description |
| :--- | :--- | :--- | :--- |
| `OTP_TTL_SECONDS` | `300` | — | OTP challenge validity window (`60`–`900` seconds) |
| `OTP_COOLDOWN_SECONDS` | `30` | — | Minimum resend wait per phone + purpose (`5`–`300` seconds) |
| `OTP_MAX_ATTEMPTS` | `5` | — | Max failed verify attempts before challenge lockout (`1`–`10`) |
| `REFRESH_TOKEN_EXPIRE_DAYS` | `30` | — | Rotating refresh-token lifetime (`1`–`90` days) |
| `SMS_PROVIDER` | `dev` | — | `dev` or `msg91` |
| `MSG91_AUTH_KEY` | — | `SMS_PROVIDER=msg91` | MSG91 Flow API v5 auth key |
| `MSG91_TEMPLATE_ID` | — | `SMS_PROVIDER=msg91` | DLT-approved MSG91 OTP template ID |
| `MSG91_SENDER_ID` | `GHARBH` | — | DLT-approved 6-char SMS sender ID |

### Provider Adapters (`ADR-009`)

Settings fail fast at startup if a live provider is enabled without its required credentials.

| Variable | Default | Required When | Description |
| :--- | :--- | :--- | :--- |
| `PAYMENT_PROVIDER` | `dev` | — | `dev` or `razorpay` |
| `RAZORPAY_KEY_ID` | — | `PAYMENT_PROVIDER=razorpay` | Razorpay API Key ID |
| `RAZORPAY_KEY_SECRET` | — | `PAYMENT_PROVIDER=razorpay` | Razorpay API Key Secret |
| `RAZORPAY_WEBHOOK_SECRET` | — | `PAYMENT_PROVIDER=razorpay` | Secret used to verify `X-Razorpay-Signature` |
| `PUSH_PROVIDER` | `dev` | — | `dev` or `expo` |
| `EXPO_ACCESS_TOKEN` | — | Optional (`PUSH_PROVIDER=expo`) | Optional Expo Push API bearer token |
| `STORAGE_PROVIDER` | `dev` | — | `dev` or `s3` (Cloudflare R2, AWS S3, or MinIO) |
| `STORAGE_BUCKET` | — | `STORAGE_PROVIDER=s3` | Target object storage bucket name |
| `STORAGE_REGION` | `auto` | `STORAGE_PROVIDER=s3` | AWS region (`ap-south-1`, `auto` for R2) |
| `STORAGE_ENDPOINT_URL` | — | `STORAGE_PROVIDER=s3` | S3-compatible endpoint URL (`https://<acct>.r2.cloudflarestorage.com`) |
| `STORAGE_ACCESS_KEY_ID` | — | `STORAGE_PROVIDER=s3` | S3/R2 access key ID |
| `STORAGE_SECRET_ACCESS_KEY` | — | `STORAGE_PROVIDER=s3` | S3/R2 secret access key |
| `STORAGE_PUBLIC_BASE_URL` | — | Optional (`STORAGE_PROVIDER=s3`) | Public CDN/bucket base URL for `public/` assets |
| `STORAGE_PRESIGN_EXPIRES_SECONDS` | `900` | — | Presigned upload/download TTL (`60`–`3600` seconds) |
| `ROUTING_PROVIDER` | `haversine` | — | `haversine`, `google`, or `osrm` |
| `GOOGLE_MAPS_API_KEY` | — | `ROUTING_PROVIDER=google` | Google Routes API v2 key |
| `OSRM_BASE_URL` | — | `ROUTING_PROVIDER=osrm` | Base URL for self-hosted OSRM instance |
| `ROUTING_TIMEOUT_SECONDS` | `2.0` | — | Upstream routing timeout before falling back to Haversine (`0.1`–`10.0`) |

---

## Seeded Development Accounts

Running `uv run python -m scripts.seed_dev` seeds an Indiranagar (Bengaluru) locality, default `PlatformConfig`, an approved kitchen (*Meenakshi's Dakshin Rasoi*) with verified documents and a menu item, plus the following test accounts:

| Role | Name | Phone | Password |
| :--- | :--- | :--- | :--- |
| `admin` | Platform Admin | `9000000001` | `AdminPass123!` |
| `support` | Kavitha Support | `9000000002` | `Support123!` |
| `customer` | Ananya Deshmukh | `9845023190` | `Customer123!` |
| `kitchen` | Meenakshi Iyer | `9880144512` | `Kitchen123!` |
| `delivery` | Vikram Nair (online) | `9741288320` | `Delivery123!` |

---

## API Surface Overview

All application endpoints are mounted under `/api/v1`.

| Module | Prefix | Key Responsibilities |
| :--- | :--- | :--- |
| **Auth & Addresses** | `/api/v1/auth` | Self-registration (`customer`/`kitchen`), password login, phone OTP request/verify (`POST /otp/request`, `/otp/verify`), rotating refresh/logout (`POST /refresh`, `/logout`), profile & notification preferences, customer address CRUD |
| **Discovery** | `/api/v1/customer` | Location-filtered kitchen discovery (`lat`/`lng`, cuisine, veg, max price, min rating, combined `daily_capacity` check, search) and kitchen menus |
| **Kitchen Ops** | `/api/v1/kitchen` | Draft application, document upload, submission, `/me` bundle, profile & operating settings, menu CRUD |
| **Uploads** | `/api/v1/uploads` | `POST /presign` — RBAC-scoped presigned `PUT` URLs for KYC/FSSAI docs and kitchen/menu/review photos |
| **Orders** | `/api/v1/orders` | Routed checkout quote (`estimated_travel_mins`, `routing_provider`), idempotent order creation (`Idempotency-Key`, rate-limited), role-scoped listing/detail (with address redaction), live rider tracking & ETA (`GET /{id}/tracking`), pre-accept cancel, UPI/COD selection (`checkout_payload`), kitchen accept/reject/prepare/delay/ready/cancel, refund listing |
| **Webhooks** | `/api/v1/webhooks` | `POST /upi` — Rate-limited, provider-verified (`X-Webhook-Signature` / `X-Razorpay-Signature`) callbacks for orders, full-plan subscriptions, and per-meal fulfilments |
| **Delivery** | `/api/v1/delivery` | Partner profile, online/location toggle (triggers waiting dispatch), live GPS ping (`POST /location`), pending offers, accept/reject, active delivery view, pickup/complete/undeliverable |
| **Subscriptions** | `/api/v1/subscriptions` | Plan publishing, editing, soft-deactivating (`POST`/`PATCH`/`DELETE /plans`) & listing, idempotent subscribe (`Idempotency-Key`, rate-limited, `full_plan`/`per_meal`, `checkout_payload`), payment retry, per-meal payment, kitchen fulfilment queue & manual dispatch, pause/resume (with pause-expiry cap), skip-next, cancel, refunds |
| **Ledger** | `/api/v1/ledger` | Kitchen earnings summary, admin platform fee charge, manual adjustments, payout settlement |
| **Reviews & Support** | `/api/v1/reviews`, `/api/v1/support` | Delivered-order reviews, support tickets, public/internal ticket notes, resolution, audited case search |
| **Operations** | `/api/v1/operations` | Undeliverable fault attribution, post-delivery/post-attribution dispute refunds, manual partner assignment, force-cancel, kitchen incident log |
| **Admin** | `/api/v1/admin` | Filtered dashboard, runtime `PlatformConfig`, locality CRUD, staff/rider provisioning, cascading user/kitchen status moderation (incl. refresh-token revocation), application queue, audited document viewer (with signed `download_url`), FSSAI compliance queue, audit logs |
| **Notifications** | `/api/v1/notifications` | Push device token registration/deactivation, inbox listing, mark read / read-all |

---

## Background Workers & Cron Jobs

Defined in `app/workers/tasks.py` (`WorkerSettings`, with `worker_startup` initializing structured JSON logging):

| Task | Trigger | Behavior |
| :--- | :--- | :--- |
| `expire_unaccepted_order` | Deferred (`kitchen_accept_seconds`) | Auto-rejects unaccepted orders, reconciles subscription orders, records kitchen timeout incidents |
| `expire_unpaid_order` | Deferred (`upi_payment_seconds`) | Auto-cancels unpaid orders after the payment window |
| `expire_unpaid_subscription` | Deferred (`upi_payment_seconds`) | Expires abandoned `pending_payment` subscriptions to release plan capacity |
| `expire_unpaid_fulfilment` | Deferred (`upi_payment_seconds`) | Expires abandoned per-meal UPI payment intents |
| `expire_delivery_offer` | Deferred (`delivery_offer_seconds`) | Expires unanswered partner offers and dispatches to the next eligible partner |
| `process_refund` | Enqueued on refund creation | Executes refund via `PaymentProvider` with exponential backoff (`30s → 2m → 10m → 30m`, max 5 attempts); alerts active admins on permanent failure |
| `deliver_push_notification` | Enqueued post-commit | Dispatches push via `PushProvider`, auto-deactivates `DeviceNotRegistered` tokens, and retries transient outages via outbox backoff |
| `send_upcoming_meal_reminders` | Cron sweep | Sends one deduplicated reminder per scheduled meal inside the IST lead window (honors `subscription_reminders` preference; prompts unpaid `per_meal` customers) |
| `auto_dispatch_due_fulfilments` | Cron sweep | Materializes today's paid subscription meals into orders within the configured slot lead window |
| `resolve_missed_fulfilments` | Cron sweep | Marks past-dated undispatched meals as `missed` and queues capped prepaid refunds |
| `expire_paused_subscriptions` | Cron sweep | Auto-cancels subscriptions paused beyond `max_subscription_pause_days`, releasing capacity and queuing pro-rata refunds |
| `sweep_overdue_timers` | Cron (`second=0` every minute) | Safety net recovering overdue timers, waiting delivery dispatch, upcoming meal reminders, due/missed/stale-paused subscriptions, expired `idempotency_keys` / `otp_challenges` / `refresh_tokens`, and due/stuck `INITIATED` refunds or `QUEUED` pushes |

---

## Running Tests & Quality Gates

The test suite runs against a dedicated PostgreSQL test database (`<DATABASE_NAME>_test`), automatically created and migrated via `alembic upgrade head` at session start, with tables truncated between tests, in-memory `FakeArqPool` and `FakeRedis`, and `httpx.MockTransport` for live-adapter verification.

Ensure PostgreSQL is running (`docker compose up -d`), then execute:

```bash
uv run ruff check .
uv run mypy app
uv run bandit -r app -ll
uv run pip-audit
uv run pytest -v
```

To run a specific test module:

```bash
uv run pytest tests/test_track4_phone_otp_and_refresh_tokens.py -v
```

---

## Production Rollout Notes

- **Live Providers (`ADR-009`, `ADR-013`):** Local dev and tests default to `PAYMENT_PROVIDER=dev`, `PUSH_PROVIDER=dev`, `SMS_PROVIDER=dev`, `STORAGE_PROVIDER=dev`, and `ROUTING_PROVIDER=haversine`. Set the corresponding provider flags and credentials in `.env` to activate Razorpay, Expo Push, MSG91, Cloudflare R2 / AWS S3, and Google Routes / OSRM without code changes.
- **Production Perimeter (`ADR-011`):** Set `APP_ENV=production`, explicit comma-separated `CORS_ORIGINS`, `TRUST_PROXY_HEADERS=true` (when behind a reverse proxy/load balancer), and leave `ENABLE_DOCS` blank so Swagger/OpenAPI routes stay disabled.