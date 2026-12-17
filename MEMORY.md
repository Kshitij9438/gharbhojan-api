# MEMORY.md — Project Knowledge & Persistent Context

> **Purpose:** Durable snapshot of `gharbhojan-api` architecture, domain state, current milestone, known stubs, and operational invariants so any engineer or AI agent can onboard in under two minutes without re-reading the entire codebase.  
> **Last Updated:** 2026-12-17 (Post-Patch 10 baseline)

---

## 1. Product & Pilot Context

- **Product:** GharBhojan — a hyperlocal two-sided home-kitchen marketplace with platform-managed delivery partners.
- **Launch Scope:** 1–2 localities in India (pilot seeded with Bengaluru / Indiranagar), ~20–50 home kitchens, INR (`Decimal`, 2 decimal places), multi-city-ready schema without hard-coded pilot geography.
- **Timezones:** All database timestamps are stored in **UTC** (`DateTime(timezone=True)`). All business calendars (`service_date`, operating days/hours, meal slot dispatch windows, FSSAI validity dates) are evaluated in **IST (`Asia/Kolkata`)**.
- **Client Surfaces Served by This API:**
  - Customer mobile app (Android/iOS)
  - Kitchen owner mobile app (Android/iOS)
  - Delivery partner mobile app (Android/iOS)
  - Admin & Support web dashboards (desktop browsers)

---

## 2. Tech Stack & Runtime Baseline

| Layer | Technology | Notes |
| :--- | :--- | :--- |
| Language & Package Manager | Python `3.12` + `uv` | Run commands with `uv run ...`; lockfile managed by `uv`. |
| API Framework | FastAPI (`app/main.py`) | Mounted under `/api/v1`; `GET /health` checks Postgres + Redis. |
| Database & ORM | PostgreSQL 16 + SQLAlchemy 2.x Async (`asyncpg`) | Pool pre-ping enabled; row-level locks (`FOR UPDATE`) on critical paths. |
| Migrations | Alembic (`alembic/versions/`) | Linear chain; current head: `f6a7b8c9d0e1` (Patch 10). |
| Background Jobs & Cron | Redis 7 + `arq` (`app/workers/tasks.py`) | 10 worker tasks + 1-minute safety-net/outbox cron (`sweep_overdue_timers`). |
| Validation & Config | Pydantic v2 + `pydantic-settings` | Env loaded from `.env` (`.env.example` committed). |
| Auth & Passwords | PyJWT (`HS256`) + `pwdlib[argon2]` | Bearer JWT; inactive/suspended users rejected on every request. |
| Test Suite | `pytest` + `pytest-asyncio` + `httpx` | **30 passing integration tests** against real Postgres (`gharbhojan_test`) upgraded via Alembic `head` + in-memory `FakeArqPool`. |

---

## 3. Core Architecture & Module Inventory

### API Routers (`app/api/v1/`)
| Router | Prefix | Core Responsibilities |
| :--- | :--- | :--- |
| `auth.py` | `/auth` | Customer/kitchen registration, login, `/me` profile & notification preferences, customer address CRUD (`POST`/`GET`/`PATCH`/`DELETE`). |
| `admin.py` | `/admin` | Operational dashboard (locality/date filters), `PlatformConfig` read/update, locality CRUD, staff/rider provisioning & status cascade, audited document viewer, doc review, application decision, FSSAI compliance review queue & update, kitchen suspend/reinstate, audit logs. |
| `kitchen.py` | `/kitchen` | Draft application (checked against locality center/radius), doc upload (requires `valid_until` on `fssai_licence`), submit, `/me`, storefront profile edit, ops config (fail-closed hours/days validation), menu CRUD & availability toggle. |
| `customer.py` | `/customer` | Location-first kitchen discovery (Haversine distance, radius filter, FSSAI filter, IST daily capacity hiding, rolling-window visibility penalty demotion, search/filters) & menu view. |
| `orders.py` | `/orders` | Checkout quote (`POST /orders/quote`), order placement, role-scoped listing/detail (`INT-004` redaction), order refunds, pre-accept customer cancel, kitchen accept/reject/prepare/delay/ready/cancel, UPI/COD payment selection. |
| `webhooks.py` | `/webhooks` | HMAC-SHA256 verified, amount-checked, idempotent `/upi` callbacks for one-time orders, full-plan subscriptions, and per-meal fulfilments, including auto-refund on late/conflicting payments. |
| `delivery.py` | `/delivery` | Partner online/offline toggle (triggers waiting-order dispatch), pending offers list/accept/reject, pickup, complete (posts earned ledger credit), undeliverable report, `/me`, `/active`. |
| `support.py` | `/operations` | Undeliverable fault attribution (`customer`/`kitchen`/`delivery_partner`/`platform`), post-delivery/post-attribution dispute refunds (`POST /orders/{id}/dispute-refund`), manual partner assignment, force-cancel (blocked on `undeliverable`), kitchen reliability incidents. |
| `subscriptions.py` | `/subscriptions` | Daily (1d) and monthly (20–31d) plans validated against kitchen slots/days, kitchen fulfilment list, subscribe (capacity includes `paused`), payment retry, customer `/mine`, per-meal UPI/COD payment with expiry, manual dispatch, refunds, pause/resume (extends elapsed days), skip-next (immediate refund), cancel (pro-rata refund). |
| `trust.py` | `/reviews`, `/support` | Delivered-order-only customer reviews (no kitchen replies), support tickets with public & staff-only internal notes, audited support case search by phone or `order_code`. |
| `ledger.py` | `/ledger` | Kitchen earnings summary (order count, gross sales, commission, adjustments, refund reversals, platform fees, pending vs settled balances), admin platform-fee charge, manual adjustments, payout settlement. |
| `notifications.py` | `/notifications` | Push device token registration/list/deactivation, persistent notification inbox, mark-read & read-all. |

### Domain Modules (`app/domain/`)
- `config.py` — `get_or_create_platform_config()` guarantees flushed defaults on fresh DBs.
- `geo.py` — IST clock helpers, Haversine distance, FSSAI validity, fail-closed `operating_hours` parser/validator, slot matching, default slot serving times (`Breakfast 08:00`, `Lunch 12:30`, `Snacks 16:30`, `Dinner 19:30` IST), and lead-time dispatch window check.
- `order_machine.py` — Authoritative order state transitions, 2-min acceptance / 5-min UPI window checks, COD eligibility rules, and pre-paid subscription fast-path on `kitchen_accept`.
- `dispatch.py` — Rolling-window `KitchenIncident` escalation (warning → reduced visibility → auto-suspend; reset on admin reinstate), nearest-partner offer dispatch, expired-offer retry budget (excluding accepted offers from later-suspended riders), and one-time admin escalation alerts.
- `ledger.py` — Centralized, idempotent kitchen ledger posting (`idempotency_key` unique in Postgres): `credit_order_delivery`, `credit_subscription_meal_earned` (earned-on-delivery for both `full_plan` and `per_meal`), and `post_dispute_refund_reversal`.
- `subscriptions.py` — Shared `materialize_fulfilment_order`, `reconcile_failed_subscription_order` (called from all failure/cancel/timeout/undeliverable paths), `remaining_refundable_amount`, and `maybe_complete_subscription`.
- `notifications.py` — Transactional vs preference-gated notification creation and post-commit push enqueueing.

---

## 4. Key Database Invariants & Constraints

- **XOR Target Integrity:** `payments` (`ck_payment_exactly_one_target`) and `refunds` (`ck_refund_exactly_one_target`) enforce that exactly one of `order_id`, `subscription_id`, or `fulfilment_id` is non-null.
- **Active Delivery Uniqueness:**
  - `uq_delivery_assignments_active_order`: `UNIQUE (order_id) WHERE failed_at IS NULL` (preserves historical failed assignments on reassignment).
  - `uq_delivery_assignments_active_partner`: `UNIQUE (partner_id) WHERE delivered_at IS NULL AND failed_at IS NULL` (blocks concurrent double-accepts).
- **Ledger Deduplication:** `uq_kitchen_ledger_entries_idempotency_key` prevents duplicate earnings or reversal postings.
- **Postgres-as-Outbox Recovery:** `refunds` (`status = 'initiated'`) and `notifications` (`push_eligible = true AND delivery_status = 'queued'`) carry `attempt_count` and `next_retry_at` and are swept by `sweep_overdue_timers` if Redis drops after DB commit.
- **Lock Ordering Convention:** Always lock `CustomerSubscription` before `SubscriptionFulfilment` to avoid deadlocks.

---

## 5. Current State: Stubs vs. Live-Ready

### Implemented & Verified (30/30 Tests Passing)
- End-to-end one-time order lifecycle (immediate, scheduled, pre-order), checkout quotes, server timers, payment gate, COD rules, and privacy redaction.
- End-to-end daily/monthly subscriptions (`full_plan` & `per_meal`), slot-windowed auto-dispatch, manual-accept mode, pause extension, immediate skip refunds, earned-on-delivery kitchen ledger, and failed-order reconciliation.
- Kitchen onboarding, audited document verification, authoritative FSSAI expiry enforcement & compliance review queue, rolling-window reliability penalties, partner suspension cascades, support tickets/search, dispute refunds, and payout settlements.

### Dev Stubs (Must Be Replaced Before Real Money)
1. **UPI Payment Gateway:** References (`UPI_DEV_*`, `UPI_SUB_*`, `UPI_MEAL_*`) are generated locally; webhook expects HMAC-SHA256 with `UPI_WEBHOOK_SECRET`. Needs live adapter (Razorpay / Cashfree) + daily reconciliation job.
2. **Refund Processor:** `process_refund` marks `Refund` as `COMPLETED` with `RFND_DEV_*` without calling an external gateway.
3. **Push Delivery:** `deliver_push_notification` simulates provider success (`PUSH_DEV_*`) and rejects `INVALID_*` tokens. Needs Expo Push / FCM adapter.
4. **Document & Image Storage:** Accepts client-supplied `file_key` / URL strings. Needs private S3 / Cloudflare R2 presigned upload & short-lived signed download URLs.

### Remaining SRS & Production-Hardening Backlog
- **Production Hardening:** GitHub Actions CI (Postgres + Redis + Alembic + pytest + ruff), `Idempotency-Key` header on `POST /orders` and `POST /subscriptions`, Redis rate limiting on auth/order endpoints, structured JSON logs + request IDs + Sentry/alerts (`NFR-015`), phone OTP & refresh/revocation tokens (`OQ-013`).
- **SRS Feature Gaps:** Live rider location & ETA (`FR-063`), review photo moderation (`FR-074`), upcoming-meal reminders (`FR-056`), subscription plan edit/deactivate (`FR-052`), date-specific menu publication (`FR-019`), subscription meals counting toward kitchen `daily_capacity` (`FR-017`), effective-dated rate rules & recurring kitchen platform fee plans (`FR-081`, `FR-086`).

---

## 6. Local Dev Accounts (`scripts/seed_dev.py`)

| Role | Phone | Password | Notes |
| :--- | :--- | :--- | :--- |
| Admin | `9000000001` | `AdminPass123!` | Platform Admin |
| Support | `9000000002` | `Support123!` | Kavitha Support |
| Customer | `9845023190` | `Customer123!` | Ananya Deshmukh |
| Kitchen | `9880144512` | `Kitchen123!` | Meenakshi's Dakshin Rasoi (Indiranagar, 4 verified docs) |
| Delivery | `9741288320` | `Delivery123!` | Vikram Nair (online in Indiranagar) |