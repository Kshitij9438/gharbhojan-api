# GharBhojan API

Backend service for **GharBhojan**, a hyperlocal home-kitchen marketplace connecting customers with verified independent home cooks, managed delivery partners, and platform operations.

Built with **FastAPI**, **PostgreSQL 16 (SQLAlchemy 2.x async + Alembic)**, and **Redis 7 + arq**, designed with deterministic server-side state machines, row-level locking, earned-on-delivery ledger accounting, and Postgres-as-outbox reliability.

---

## Core Capabilities

- **Role-Based Access Control (RBAC):** Distinct JWT-authenticated surfaces for `customer`, `kitchen`, `delivery`, `support`, and `admin` roles with Argon2 password hashing and active-account checks on login and every request.
- **Kitchen Onboarding & FSSAI Compliance:** Draft → submit → document verification → approval workflow with 4 mandatory verification documents, audited document access, FSSAI expiry enforcement across discovery/checkout/kitchen transitions/dispatch, an admin compliance review queue, and automatic cancellation/refund of pre-pickup orders on kitchen suspension.
- **Location-First Discovery & Checkout:** Haversine radius serviceability, distance-based delivery fees, IST `service_date` daily capacity limits, operating day/hour and taxonomy/clock-validated meal-slot enforcement, single-kitchen carts, immutable order/item snapshots, and pre-checkout quotes.
- **Authoritative Order & Payment Lifecycle:**
  - Server-enforced 2-minute kitchen acceptance window and 5-minute payment window.
  - Hard payment-before-preparation gate (UPI webhook verification or eligible COD selection).
  - Configurable COD safeguards (max order value, prepaid first order, suspension after failed COD deliveries).
  - HMAC-SHA256 verified, idempotent UPI webhook handler with automatic refunds for late or conflicting payments, plus payment-level and per-target refund caps across every refund path.
- **Daily & Monthly Meal Subscriptions:** Supports `full_plan` (upfront) and `per_meal` billing, eligible weekday scheduling, bounded pause (`max_subscription_pause_days`) with expiry auto-cancel/refund and forward date extension on resume, immediate meal-skip refunds, pro-rata cancellation refunds, configurable auto-confirm vs. manual acceptance, `is_open`-gated manual dispatch, and slot-windowed auto-dispatch.
- **Managed Delivery Dispatch & Reliability:** Nearest online idle partner selection with post-commit timer enqueueing, offer expiration & retry loop, admin escalation and manual assignment, partial unique DB indexes preventing double-assignment and preserving reassignment history, undeliverable fault attribution, and rolling-window kitchen reliability penalties.
- **Earned-on-Delivery Kitchen Ledger:** Idempotent ledger entries separating one-time order payouts, customer meal subscriptions, manual adjustments, isolated dispute refund reversals, and kitchen platform fees—crediting kitchens only upon earned fulfilment (or explicit no-refund closure) so cancellations never create negative clawbacks.
- **Notifications & Outbox Recovery:** Persistent in-app notification inbox, push device token registry, transactional bypass of optional opt-outs, and a periodic `arq` cron safety net recovering overdue timers, stale paused plans, stuck refunds, and queued pushes.

---

## Architecture & Project Layout

```text
gharbhojan-api/
├── .github/workflows/ci.yml  # GitHub Actions CI (ruff, mypy, bandit, pip-audit, Alembic, pytest)
├── alembic/                  # Async Alembic config and 15 sequential migrations
│   └── versions/
├── app/
│   ├── api/v1/               # Role-scoped REST routers
│   │   ├── admin.py          # Dashboard, config, localities, users, onboarding, FSSAI, audits
│   │   ├── auth.py           # Registration, login, profile, customer addresses
│   │   ├── customer.py       # Location-based kitchen discovery and menus
│   │   ├── delivery.py       # Partner availability, offers, pickup, completion, failures
│   │   ├── kitchen.py        # Onboarding application, docs, ops, profile, menu CRUD
│   │   ├── ledger.py         # Kitchen earnings summary, platform fees, adjustments, payouts
│   │   ├── notifications.py  # Device tokens and notification inbox
│   │   ├── orders.py         # Quotes, placement, payment selection, kitchen transitions
│   │   ├── subscriptions.py  # Plans, subscriptions, per-meal pay, dispatch, pause/skip/cancel
│   │   ├── support.py        # Undeliverable attribution, dispute refunds, manual assign, force-cancel
│   │   ├── trust.py          # Completed-order reviews, support tickets, notes, audited search
│   │   └── webhooks.py       # HMAC-verified UPI payment webhook
│   ├── core/                 # Settings, async SQLAlchemy engine/session, JWT/Argon2, audit helper
│   ├── domain/               # Pure business rules (order state machine, geo/IST, dispatch, ledger, subs)
│   ├── models/               # SQLAlchemy 2.x ORM models & DB constraints
│   ├── schemas/              # Pydantic v2 request/response contracts
│   ├── workers/tasks.py      # arq background jobs & 1-minute outbox/timer sweep cron
│   └── main.py               # FastAPI app, lifespan (Redis/arq), CORS, /health
├── docs/                     # Governance specs (MCP audit, quality gates, 5 agent roles)
├── references/               # Verified API contracts, state machines, financial rules & SRS
├── scripts/
│   └── seed_dev.py           # Idempotent development seed data (Bengaluru / Indiranagar)
├── tests/                    # End-to-end async integration tests against real PostgreSQL (35 tests)
├── compose.yaml              # PostgreSQL 16 + Redis 7 services
└── pyproject.toml            # Python 3.12+ dependencies & tool configs managed via uv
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

Update `.env` with secure local secrets (see [Environment Variables](#environment-variables)).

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
- **Swagger UI:** `http://localhost:8000/docs`
- **ReDoc:** `http://localhost:8000/redoc`

---

## Environment Variables

| Variable | Required | Constraint / Default | Description |
| :--- | :---: | :--- | :--- |
| `DATABASE_URL` | Yes | `postgresql+asyncpg://...` | Async PostgreSQL connection DSN |
| `REDIS_URL` | Yes | `redis://localhost:6379/0` | Redis DSN used for health checks and `arq` queues |
| `JWT_SECRET` | Yes | Minimum 32 characters | Secret key for signing HS256 access tokens |
| `UPI_WEBHOOK_SECRET` | Yes | Minimum 16 characters | HMAC-SHA256 shared secret for verifying `X-Webhook-Signature` |
| `JWT_ALGORITHM` | No | `HS256` | JWT signing algorithm |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | No | `1440` (24 hours) | Access token lifetime in minutes |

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
| **Auth & Addresses** | `/api/v1/auth` | Self-registration (`customer`/`kitchen`), login, profile & notification preferences, customer address CRUD |
| **Discovery** | `/api/v1/customer` | Location-filtered kitchen discovery (`lat`/`lng`, cuisine, veg, max price, min rating, search) and kitchen menus |
| **Kitchen Ops** | `/api/v1/kitchen` | Draft application, document upload, submission, `/me` bundle, profile & operating settings, menu CRUD |
| **Orders** | `/api/v1/orders` | Checkout quote, order creation, role-scoped listing/detail (with address redaction), pre-accept cancel, UPI/COD selection, kitchen accept/reject/prepare/delay/ready/cancel, refund listing |
| **Webhooks** | `/api/v1/webhooks` | `POST /upi` — HMAC-SHA256 verified callbacks for orders, full-plan subscriptions, and per-meal fulfilments |
| **Delivery** | `/api/v1/delivery` | Partner profile, online/location toggle (triggers waiting dispatch), pending offers, accept/reject, active delivery view, pickup/complete/undeliverable |
| **Subscriptions** | `/api/v1/subscriptions` | Plan publishing & listing, subscribe (`full_plan`/`per_meal`), payment retry, per-meal payment, kitchen fulfilment queue & manual dispatch, pause/resume (with pause-expiry cap), skip-next, cancel, refunds |
| **Ledger** | `/api/v1/ledger` | Kitchen earnings summary, admin platform fee charge, manual adjustments, payout settlement |
| **Reviews & Support** | `/api/v1/reviews`, `/api/v1/support` | Delivered-order reviews, support tickets, public/internal ticket notes, resolution, audited case search |
| **Operations** | `/api/v1/operations` | Undeliverable fault attribution, post-delivery/post-attribution dispute refunds, manual partner assignment, force-cancel, kitchen incident log |
| **Admin** | `/api/v1/admin` | Filtered dashboard, runtime `PlatformConfig`, locality CRUD, staff/rider provisioning, cascading user/kitchen status moderation, application queue, audited document viewer, FSSAI compliance queue, audit logs |
| **Notifications** | `/api/v1/notifications` | Push device token registration/deactivation, inbox listing, mark read / read-all |

---

## Background Workers & Cron Jobs

Defined in `app/workers/tasks.py` (`WorkerSettings`):

| Task | Trigger | Behavior |
| :--- | :--- | :--- |
| `expire_unaccepted_order` | Deferred (`kitchen_accept_seconds`) | Auto-rejects unaccepted orders, reconciles subscription orders, records kitchen timeout incidents |
| `expire_unpaid_order` | Deferred (`upi_payment_seconds`) | Auto-cancels unpaid orders after the payment window |
| `expire_unpaid_subscription` | Deferred (`upi_payment_seconds`) | Expires abandoned `pending_payment` subscriptions to release plan capacity |
| `expire_unpaid_fulfilment` | Deferred (`upi_payment_seconds`) | Expires abandoned per-meal UPI payment intents |
| `expire_delivery_offer` | Deferred (`delivery_offer_seconds`) | Expires unanswered partner offers and dispatches to the next eligible partner |
| `process_refund` | Enqueued on refund creation | Executes refund payout via provider adapter, marks completed, and notifies customer |
| `deliver_push_notification` | Enqueued post-commit | Dispatches push notification to active `UserDeviceToken` records and tracks delivery status |
| `auto_dispatch_due_fulfilments` | Cron sweep | Materializes today's paid subscription meals into orders within the configured slot lead window |
| `resolve_missed_fulfilments` | Cron sweep | Marks past-dated undispatched meals as `missed` and queues capped prepaid refunds |
| `expire_paused_subscriptions` | Cron sweep | Auto-cancels subscriptions paused beyond `max_subscription_pause_days`, releasing capacity and queuing pro-rata refunds |
| `sweep_overdue_timers` | Cron (`second=0` every minute) | Safety net recovering overdue timers, waiting delivery dispatch, due/missed/stale-paused subscriptions, and stuck `INITIATED` refunds or `QUEUED` pushes |

---

## Running Tests & Quality Gates

The test suite runs against a dedicated PostgreSQL test database (`<DATABASE_NAME>_test`), automatically created and migrated via `alembic upgrade head` at session start, with tables truncated between tests and an in-memory `FakeArqPool` for deterministic worker verification.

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
uv run pytest tests/test_patch11_refund_caps_slots_pause_and_suspension.py -v
```

---

## Development Stubs & Pre-Production Notes

The following external integrations currently use deterministic dev adapters and should be swapped for production providers before launch:

- **UPI Payments & Refunds:** `provider_reference` (`UPI_DEV_*`, `UPI_SUB_*`, `UPI_MEAL_*`) and `process_refund` (`RFND_DEV_*`) simulate gateway execution; wire your payment gateway SDK and webhook secret.
- **Push Notifications:** `deliver_push_notification` simulates FCM/APNs delivery (`PUSH_DEV_*`) and fails on missing tokens or tokens prefixed with `INVALID_`.
- **Document Storage:** Verification documents store `file_key` references; integrate encrypted object storage with presigned upload/download URLs.
- **CORS:** `app/main.py` currently allows `localhost` ports (`8081`, `19006`, `3000`); move allowed origins into environment configuration for staging/production.