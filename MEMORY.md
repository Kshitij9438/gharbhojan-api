# MEMORY.md — Project Knowledge & Persistent Context

> **Purpose:** Durable snapshot of `gharbhojan-api` architecture, domain state, current milestone, known stubs, and operational invariants so any engineer or AI agent can onboard in under two minutes without re-reading the entire codebase.  
> **Last Updated:** 2026-12-18 (Post-Patch 11 baseline)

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
| Migrations | Alembic (`alembic/versions/`) | Linear chain (15 revisions); current head: `a7b8c9d0e1f2` (Patch 11). |
| Background Jobs & Cron | Redis 7 + `arq` (`app/workers/tasks.py`) | 11 worker tasks + 1-minute safety-net/outbox cron (`sweep_overdue_timers`). |
| Validation & Config | Pydantic v2 + `pydantic-settings` | Env loaded from `.env` (`.env.example` committed). |
| Auth & Passwords | PyJWT (`HS256`) + `pwdlib[argon2]` | Bearer JWT; inactive/suspended users rejected on login (`403`) and every request (`401`). |
| Quality & CI Gates | GitHub Actions (`.github/workflows/ci.yml`), `ruff`, `mypy`, `bandit`, `pip-audit` | All static, security, migration round-trip, and integration gates run on push/PR to `main`. |
| Test Suite | `pytest` + `pytest-asyncio` + `httpx` | **35 passing integration tests** against real Postgres (`gharbhojan_test`) upgraded via Alembic `head` + in-memory `FakeArqPool`. |

---

## 3. Core Architecture & Module Inventory

### API Routers (`app/api/v1/`)
| Router | Prefix | Core Responsibilities |
| :--- | :--- | :--- |
| `auth.py` | `/auth` | Customer/kitchen registration (`409` on duplicate phone/email), login (`403` for non-active accounts), `/me` profile & notification preferences, customer address CRUD (`POST`/`GET`/`PATCH`/`DELETE`). |
| `admin.py` | `/admin` | Operational dashboard (locality/date filters), `PlatformConfig` read/update (including `max_subscription_pause_days`), locality CRUD (`409` on duplicate city/name), staff/rider provisioning & status cascade, audited document viewer, doc review, application decision, FSSAI compliance review queue & update, kitchen suspend/reinstate (auto-cancelling & refunding pre-pickup in-flight orders), audit logs. |
| `kitchen.py` | `/kitchen` | Draft application (checked against locality center/radius), doc upload (restricted to `draft`/`correction_required`; requires `valid_until` on `fssai_licence`), submit, `/me`, storefront profile edit, ops config (fail-closed hours/days and validated meal slots), menu CRUD & availability toggle. |
| `customer.py` | `/customer` | Location-first kitchen discovery (Haversine distance, radius filter, FSSAI filter, IST daily capacity hiding, rolling-window visibility penalty demotion, search/filters) & menu view. |
| `orders.py` | `/orders` | Checkout quote (`POST /orders/quote`), order placement, role-scoped listing/detail (`INT-004` redaction), order refunds, pre-accept customer cancel, kitchen accept/reject/prepare/delay/ready/cancel (active + FSSAI guarded on accept/prepare/ready; capped refunds on cancel), UPI/COD payment selection. |
| `webhooks.py` | `/webhooks` | HMAC-SHA256 verified, amount-checked, idempotent `/upi` callbacks for one-time orders, full-plan subscriptions, and per-meal fulfilments, including auto-refund on late/conflicting payments. |
| `delivery.py` | `/delivery` | Partner online/offline toggle (triggers post-commit waiting-order dispatch), pending offers list/accept/reject, pickup, complete (posts earned ledger credit), undeliverable report, `/me`, `/active`. |
| `support.py` | `/operations` | Undeliverable fault attribution (`customer`/`kitchen`/`delivery_partner`/`platform`) with capped refunds, post-delivery/post-attribution dispute refunds (`POST /orders/{id}/dispute-refund`, blocked on unattributed undeliverable orders and capped per order/meal), manual partner assignment, force-cancel (blocked on `undeliverable`; credits kitchen on ordinary paid orders when `issue_refund=false`), kitchen reliability incidents. |
| `subscriptions.py` | `/subscriptions` | Daily (1d) and monthly (20–31d) plans with validated meal slots/days, kitchen fulfilment list, subscribe (capacity includes `paused`), payment retry, customer `/mine`, per-meal UPI/COD payment with expiry, manual dispatch (requires `kitchen.is_open`), refunds, pause/resume (tracks `paused_at`, enforces `max_subscription_pause_days`, extends elapsed days), skip-next (immediate capped refund), cancel (pro-rata refund). |
| `trust.py` | `/reviews`, `/support` | Delivered-order-only customer reviews (no kitchen replies), support tickets with public & staff-only internal notes, audited support case search by phone or `order_code`. |
| `ledger.py` | `/ledger` | Kitchen earnings summary (positive completed order count, gross sales, commission, adjustments, isolated `refund_reversal:` reversals, platform fees, pending vs settled balances), admin platform-fee charge, manual adjustments, payout settlement (`409` on duplicate `provider_reference`). |
| `notifications.py` | `/notifications` | Push device token registration/list/deactivation, persistent notification inbox, mark-read & read-all. |

### Domain Modules (`app/domain/`)
- `config.py` — `get_or_create_platform_config()` guarantees flushed defaults on fresh DBs.
- `geo.py` — IST clock helpers, Haversine distance, FSSAI validity, fail-closed `operating_hours` parser/validator, meal-slot taxonomy/clock validator (`validate_meal_slot`/`validate_meal_slots`), slot matching, default slot serving times (`Breakfast 08:00`, `Lunch 12:30`, `Snacks 16:30`, `Dinner 19:30` IST), and lead-time dispatch window check.
- `order_machine.py` — Authoritative order state transitions, 2-min acceptance / 5-min UPI window checks, COD eligibility rules, and pre-paid subscription fast-path on `kitchen_accept`.
- `dispatch.py` — Rolling-window `KitchenIncident` escalation (warning → reduced visibility → auto-suspend; reset on admin reinstate), `cancel_inflight_orders_on_kitchen_suspension()` (cancels/refunds pre-pickup orders and alerts admins on in-transit runs), nearest-partner offer dispatch with post-commit `DeferredJob` collection, expired-offer retry budget, and one-time admin escalation alerts.
- `ledger.py` — Centralized, idempotent kitchen ledger posting (`idempotency_key` unique in Postgres): `credit_order_delivery`, `credit_subscription_meal_earned` (earned-on-delivery for both `full_plan` and `per_meal`), and `post_dispute_refund_reversal` (supporting explicit `basis_amount` for `1/N` subscription shares).
- `subscriptions.py` — Shared `materialize_fulfilment_order`, `reconcile_failed_subscription_order`, `cancel_subscription_and_queue_refunds`, `remaining_refundable_amount`, `remaining_target_refundable_amount`, and `maybe_complete_subscription`.
- `notifications.py` — Transactional vs preference-gated notification creation and post-commit push enqueueing.

---

## 4. Key Database Invariants & Constraints

- **XOR Target Integrity:** `payments` (`ck_payment_exactly_one_target`) and `refunds` (`ck_refund_exactly_one_target`) enforce that exactly one of `order_id`, `subscription_id`, or `fulfilment_id` is non-null.
- **Double-Cap Refund Safety:** Every refund path enforces both payment-level (`remaining_refundable_amount`) and per-target (`remaining_target_refundable_amount`) caps so repeated disputes or attributions can never double-refund or drain a shared `FULL_PLAN` payment pool.
- **Active Delivery Uniqueness:**
  - `uq_delivery_assignments_active_order`: `UNIQUE (order_id) WHERE failed_at IS NULL` (preserves historical failed assignments on reassignment).
  - `uq_delivery_assignments_active_partner`: `UNIQUE (partner_id) WHERE delivered_at IS NULL AND failed_at IS NULL` (blocks concurrent double-accepts).
- **Ledger Deduplication:** `uq_kitchen_ledger_entries_idempotency_key` prevents duplicate earnings, legacy migration reversals, or dispute reversal postings.
- **Postgres-as-Outbox Recovery:** `refunds` (`status = 'initiated'`) and `notifications` (`push_eligible = true AND delivery_status = 'queued'`) carry `attempt_count` and `next_retry_at` and are swept by `sweep_overdue_timers` if Redis drops after DB commit.
- **Lock Ordering Convention:** Always lock `CustomerSubscription` before `SubscriptionFulfilment` to avoid deadlocks.

---

## 5. Current State: Stubs vs. Live-Ready

### Implemented & Verified (35/35 Tests Passing, CI Green)
- End-to-end one-time order lifecycle (immediate, scheduled, pre-order), checkout quotes, server timers, payment gate, COD rules, no-refund force-cancel accounting, suspension in-flight cancellation, and privacy redaction.
- End-to-end daily/monthly subscriptions (`full_plan` & `per_meal`), validated taxonomy/clocked meal slots, slot-windowed auto-dispatch, `is_open`-gated manual dispatch, manual-accept mode, bounded pause (`max_subscription_pause_days`) with expiry auto-cancel/refund, immediate skip refunds, earned-on-delivery kitchen ledger, legacy upfront credit migration, and failed-order reconciliation.
- Kitchen onboarding, audited document verification, authoritative FSSAI expiry enforcement & compliance review queue, rolling-window reliability penalties, owner/kitchen/partner suspension cascades, support tickets/search, capped dispute refunds, payout settlements, and GitHub Actions CI (`ruff`, `mypy`, `bandit`, `pip-audit`, Alembic round-trip, `pytest`).

### Dev Stubs (Must Be Replaced Before Real Money)
1. **UPI Payment Gateway:** References (`UPI_DEV_*`, `UPI_SUB_*`, `UPI_MEAL_*`) are generated locally; webhook expects HMAC-SHA256 with `UPI_WEBHOOK_SECRET`. Needs live adapter (Razorpay / Cashfree) + daily reconciliation job.
2. **Refund Processor:** `process_refund` marks `Refund` as `COMPLETED` with `RFND_DEV_*` without calling an external gateway (and retry/backoff failure handling should be wired together with the live adapter).
3. **Push Delivery:** `deliver_push_notification` simulates provider success (`PUSH_DEV_*`) and rejects `INVALID_*` tokens. Needs Expo Push / FCM adapter.
4. **Document & Image Storage:** Accepts client-supplied `file_key` / URL strings. Needs private S3 / Cloudflare R2 presigned upload & short-lived signed download URLs.

### Remaining SRS & Production-Hardening Backlog
- **Production Hardening:** `Idempotency-Key` header on `POST /orders` and `POST /subscriptions`, Redis rate limiting on auth/order/webhook endpoints, structured JSON logs + request IDs + Sentry/alerts (`NFR-015`), env-driven CORS & production `/docs` toggle, phone OTP & refresh/revocation tokens (`OQ-013`).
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