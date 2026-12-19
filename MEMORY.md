# MEMORY.md — Project Knowledge & Persistent Context

> **Purpose:** Durable snapshot of `gharbhojan-api` architecture, domain state, current milestone, provider integrations, perimeter hardening, and operational invariants so any engineer or AI agent can onboard in under two minutes without re-reading the entire codebase.  
> **Last Updated:** 2026-12-19 (Post-Track 4 — Phone OTP Auth & Rotating Refresh Tokens)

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
| API Framework | FastAPI `0.3.0` (`app/main.py` via `create_app()`) | 13 routers mounted under `/api/v1`; `GET /health` checks Postgres + Redis; `perimeter_middleware` handles `X-Request-ID`, rate limiting, security headers, and JSON request logging. |
| HTTP Client | `httpx` | Runtime async HTTP client for Razorpay, Expo Push, MSG91 SMS, Google Routes, and OSRM adapters. |
| Database & ORM | PostgreSQL 16 + SQLAlchemy 2.x Async (`asyncpg`) | Pool pre-ping enabled; row-level locks (`FOR UPDATE`) on critical paths (no external HTTP calls under row locks). |
| Migrations | Alembic (`alembic/versions/`) | Linear chain (17 revisions); current head: `c9d0e1f2a3b4` (Track 4 `phone_verified_at`, `otp_challenges`, `refresh_tokens`). |
| Background Jobs & Cron | Redis 7 + `arq` (`app/workers/tasks.py`) | 12 worker tasks + 1-minute safety-net/outbox cron (`sweep_overdue_timers`) with exponential backoff (`30s → 2m → 10m → 30m`), upcoming meal reminders, and expired `idempotency_keys` / `otp_challenges` / `refresh_tokens` cleanup. |
| Validation & Config | Pydantic v2 + `pydantic-settings` | Env loaded from `.env` (`.env.example` committed); live provider credentials (incl. MSG91) and production `CORS_ORIGINS` fail-fast validated at startup. |
| Auth & Passwords | PyJWT (`HS256`) + `pwdlib[argon2]` + SMS OTP + Rotating Refresh Tokens | Password + phone OTP auth (`OQ-013`), HMAC-SHA256 OTP challenges, SHA-256 hashed rotating refresh tokens with reuse detection; inactive/suspended users rejected on login/OTP (`403`) and every request (`401`). |
| Quality & CI Gates | GitHub Actions (`.github/workflows/ci.yml`), `ruff`, `mypy`, `bandit`, `pip-audit` | All static, security, migration round-trip, and integration gates pass across **61 source files**. |
| Test Suite | `pytest` + `pytest-asyncio` + `httpx` | **53 passing integration tests** against real Postgres (`gharbhojan_test`) upgraded via Alembic `head` + in-memory `FakeArqPool` & `FakeRedis`. |

---

## 3. Core Architecture & Module Inventory

### API Routers (`app/api/v1/`)
| Router | Prefix | Core Responsibilities |
| :--- | :--- | :--- |
| `auth.py` | `/auth` | Customer/kitchen password registration (`409` on duplicate phone/email), password login (`403` for non-active accounts), phone OTP request & verify (`POST /otp/request`, `POST /otp/verify` with 30s cooldown, 5-attempt lockout, single-use `FOR UPDATE`, `phone_verified_at` stamping), rotating refresh tokens & logout (`POST /refresh` with reuse detection, `POST /logout`), `/me` profile & notification preferences, customer address CRUD (`POST`/`GET`/`PATCH`/`DELETE`). |
| `admin.py` | `/admin` | Operational dashboard (locality/date filters), `PlatformConfig` read/update (including `max_subscription_pause_days`), locality CRUD (`409` on duplicate city/name), staff/rider provisioning & status cascade (revokes all active refresh tokens on suspension/deactivation), audited document viewer (with short-lived signed `download_url`), doc review, application decision, FSSAI compliance review queue & update, kitchen suspend/reinstate (auto-cancelling & refunding pre-pickup in-flight orders), audit logs. |
| `kitchen.py` | `/kitchen` | Draft application (checked against locality center/radius), doc upload (restricted to `draft`/`correction_required`; requires `valid_until` on `fssai_licence`), submit, `/me`, storefront profile edit, ops config (fail-closed hours/days and validated meal slots), menu CRUD & availability toggle. |
| `customer.py` | `/customer` | Location-first kitchen discovery (offline Haversine distance, radius filter, FSSAI filter, IST daily capacity hiding counting both orders and undispatched subscription meals, rolling-window visibility penalty demotion, search/filters) & menu view. |
| `orders.py` | `/orders` | Checkout quote (`POST /orders/quote` with routed distance, `estimated_travel_mins`, `routing_provider`, combined daily capacity check), idempotent order placement (`Idempotency-Key` supported; computes external route *before* locking `Kitchen`), role-scoped listing/detail (`INT-004` redaction), live rider tracking & ETA (`GET /{id}/tracking` during active delivery legs), order refunds, pre-accept customer cancel, kitchen accept/reject/prepare/delay/ready/cancel (active + FSSAI guarded on accept/prepare/ready; capped refunds on cancel), UPI/COD payment selection (returns `checkout_payload` via `PaymentProvider`). |
| `webhooks.py` | `/webhooks` | Provider-verified (`X-Webhook-Signature` or `X-Razorpay-Signature`), amount-checked, idempotent `/upi` callbacks for one-time orders, full-plan subscriptions, and per-meal fulfilments, including auto-refund on late/conflicting payments. |
| `delivery.py` | `/delivery` | Partner online/offline toggle (triggers post-commit waiting-order dispatch), live GPS ping (`POST /location`), pending offers list/accept/reject, pickup, complete (posts earned ledger credit), undeliverable report, `/me`, `/active`. |
| `support.py` | `/operations` | Undeliverable fault attribution (`customer` credits kitchen; `kitchen`/`delivery_partner`/`platform` issue capped refunds), post-delivery/post-attribution dispute refunds (`POST /orders/{id}/dispute-refund`, blocked on unattributed undeliverable orders and capped per order/meal), manual partner assignment, force-cancel (blocked on `undeliverable`; credits kitchen on ordinary paid orders when `issue_refund=false`), kitchen reliability incidents. |
| `subscriptions.py` | `/subscriptions` | Daily (1d) and monthly (20–31d) plans with create/edit/soft-deactivate (`POST`/`PATCH`/`DELETE /plans`) and validated meal slots/days, kitchen fulfilment list, idempotent subscribe (`Idempotency-Key` supported; capacity includes `paused`; returns `checkout_payload`), payment retry, customer `/mine`, per-meal UPI/COD payment with expiry (`checkout_payload`), manual dispatch (requires `kitchen.is_open`), refunds, pause/resume (tracks `paused_at`, blocks empty pause with `409`, enforces `max_subscription_pause_days`, extends elapsed days), skip-next (immediate capped refund), cancel (pro-rata refund). |
| `trust.py` | `/reviews`, `/support` | Delivered-order-only customer reviews (no kitchen replies), support tickets with public & staff-only internal notes, audited support case search by phone or `order_code`. |
| `ledger.py` | `/ledger` | Kitchen earnings summary (positive completed order count, gross sales, commission, adjustments, isolated `refund_reversal:` reversals, platform fees, pending vs settled balances), admin platform-fee charge, manual adjustments, payout settlement (`409` on duplicate `provider_reference`). |
| `notifications.py` | `/notifications` | Push device token registration/list/deactivation, persistent notification inbox, mark-read & read-all. |
| `uploads.py` | `/uploads` | `POST /presign` — RBAC-scoped presigned `PUT` URL generator (`verification_document`, `kitchen_cover`, `menu_item_photo`, `review_photo`) with MIME allowlist, file-size ceiling, and server-owned `private/` vs `public/` key prefixes. |

### Core Infrastructure (`app/core/`)
- `config.py` — `Settings` with env-driven runtime flags (`APP_ENV`, `CORS_ORIGINS`, `ENABLE_DOCS`, `TRUST_PROXY_HEADERS`, `LOG_LEVEL`, `LOG_FORMAT`, rate-limit buckets, `IDEMPOTENCY_TTL_HOURS`, OTP & refresh-token settings) and fail-fast live provider + production CORS validation.
- `security.py` — Argon2 password hashing, HS256 JWT issuance/validation, HMAC-SHA256 OTP generation/verification, SHA-256 refresh-token issuance/revocation, and `purge_expired_auth_artifacts()`.
- `idempotency.py` — Postgres-backed `Idempotency-Key` lifecycle (`claim_idempotency_key`, `complete_idempotency_record`, `purge_expired_idempotency_keys`) with SHA-256 request-body fingerprinting, `409` payload-mismatch/in-progress detection, and `X-Idempotency-Replayed: true` replay headers.
- `rate_limit.py` — Redis `ZSET` sliding-window rate limiter (`auth` covering login/register/OTP/refresh, `orders`, `webhooks` buckets) with `429` + `Retry-After` / `X-RateLimit-*` headers and fail-open behavior on transient Redis outages.
- `logging.py` — `JsonFormatter` / `TextFormatter`, `configure_logging()`, `sanitize_request_id()`, and `request_id_ctx` (`contextvars`) shared across HTTP middleware and `arq` workers.
- `database.py`, `audit.py` — Async SQLAlchemy session factory and `record_audit()`.

### Provider Integrations (`app/integrations/`, ADR-009 & ADR-013)
- `base.py` — `Protocol` contracts (`PaymentProvider`, `PushProvider`, `SmsProvider`, `StorageProvider`, `RoutingProvider`), typed `ProviderError(retryable=...)`, `WebhookAuthError`, `WebhookPayloadError`, and result dataclasses.
- `payments.py` — `DevPaymentProvider` (default) + `RazorpayPaymentProvider` (UPI Orders, captured-payment lookup, Refunds, `X-Razorpay-Signature` HMAC verification).
- `push.py` — `DevPushProvider` (default) + `ExpoPushProvider` (Expo Push API v2; surfaces `DeviceNotRegistered` invalid tokens for auto-deactivation and retryable ticket errors).
- `sms.py` — `DevSmsProvider` (default) + `Msg91SmsProvider` (MSG91 Flow API v5 for India DLT-compliant transactional OTP SMS).
- `storage.py` — `DevStorageProvider` (default) + `S3SigV4StorageProvider` (pure-Python AWS SigV4 presigned `PUT`/`GET` with zero `boto3` dependency; works with Cloudflare R2, AWS S3, and MinIO).
- `routing.py` — `HaversineRoutingProvider` (default) + `GoogleRoutesProvider` (Routes API v2) + `OsrmRoutingProvider` + `FallbackRoutingProvider` (strict `ROUTING_TIMEOUT_SECONDS=2.0` timeout falling back to Haversine).
- `__init__.py` — Env-driven cached factories (`get_*_provider()`) and runtime/test override hooks (`set_providers()`, `reset_providers()`).

### Domain Modules (`app/domain/`)
- `capacity.py` — `count_kitchen_daily_load()` combining non-cancelled/non-rejected `Order` rows and undispatched `SubscriptionFulfilment` rows (`order_id IS NULL`) per IST `service_date` (`FR-017`).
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
- **Auth Token & OTP Hygiene:** `otp_challenges` stores only `HMAC-SHA256` digests (never plaintext OTPs); `refresh_tokens` enforces `uq_refresh_tokens_token_hash` on `SHA-256` digests and revokes all user sessions on rotated-token replay or admin suspension.
- **Ledger & Request Deduplication:** `uq_kitchen_ledger_entries_idempotency_key` prevents duplicate earnings/reversal postings; `uq_idempotency_user_endpoint_key` on `idempotency_keys` prevents duplicate order/subscription creation across retries and Redis restarts.
- **Postgres-as-Outbox Recovery & Backoff:** `refunds` (`status = 'initiated'`) and `notifications` (`push_eligible = true AND delivery_status = 'queued'`) carry `attempt_count` and `next_retry_at`. Transient provider errors schedule exponential backoff (`30s → 2m → 10m → 30m`, max 5 attempts) picked up by `sweep_overdue_timers`; permanently failed refunds alert all active admins.
- **Lock Ordering Convention:** Always lock `CustomerSubscription` before `SubscriptionFulfilment` to avoid deadlocks; never execute external network I/O while holding a `FOR UPDATE` row lock.

---

## 5. Current State: Live-Ready Pilot Baseline vs. Remaining Backlog

### Implemented & Verified (53/53 Tests Passing, CI Green)
- End-to-end one-time order lifecycle (immediate, scheduled, pre-order), routed checkout quotes, server timers, payment gate, COD rules, customer-fault & no-refund force-cancel accounting, suspension in-flight cancellation, privacy redaction, and live rider location/ETA tracking.
- End-to-end daily/monthly subscriptions (`full_plan` & `per_meal`), plan edit/soft-deactivate, validated taxonomy/clocked meal slots, combined daily capacity enforcement (`FR-017`), deduplicated upcoming-meal reminders (`FR-056`), slot-windowed auto-dispatch, `is_open`-gated manual dispatch, manual-accept mode, bounded pause (`max_subscription_pause_days`) with empty-pause guard and expiry auto-cancel/refund, immediate skip refunds, earned-on-delivery kitchen ledger, legacy upfront credit migration, and failed-order reconciliation.
- Kitchen onboarding, audited document verification with signed download URLs, authoritative FSSAI expiry enforcement & compliance review queue, rolling-window reliability penalties, owner/kitchen/partner suspension cascades, support tickets/search, capped dispute refunds, payout settlements, and GitHub Actions CI (`ruff`, `mypy`, `bandit`, `pip-audit`, Alembic round-trip, `pytest`).
- **Track 1 Live Provider Adapters (`ADR-009`):** Env-driven `Protocol` adapters for Razorpay, Expo Push, S3 SigV4 (R2/S3/MinIO), and Google Routes / OSRM (with 2s Haversine fallback).
- **Track 2 Production Perimeter Hardening (`ADR-011`):** Durable Postgres `Idempotency-Key` on `POST /orders` & `POST /subscriptions` (with cron TTL purge), Redis `ZSET` sliding-window rate limiting (`auth`/`orders`/`webhooks`, fail-open on Redis error), env-driven `CORS_ORIGINS` & production `/docs` toggle, baseline security headers, and structured JSON logging with `X-Request-ID`.
- **Track 3 Pilot SRS Features (`ADR-012`):** Subscription meals counted in kitchen `daily_capacity` without double-counting (`FR-017`), subscription plan edit & soft-deactivate (`FR-052`), preference-respecting upcoming-meal reminders (`FR-056`), and live rider GPS ping + active-delivery tracking/ETA (`FR-063`).
- **Track 4 Phone OTP & Refresh Tokens (`ADR-013`):** Passwordless phone OTP login/registration (`POST /auth/otp/request`, `/otp/verify`) with `SmsProvider` (`dev` / `msg91`), rotating SHA-256 refresh tokens (`POST /auth/refresh`, `/logout`) with reuse detection and suspension cascade, and cron expiry cleanup.

### Remaining Backlog (Ordered by Priority)
1. **Staging & Production Deploy Prep:** Multi-stage `uv` production `Dockerfile`, `.dockerignore`, separate API (`uvicorn`) and `arq` worker entrypoints, Railway/Render deployment configuration, and daily payment-gateway reconciliation job.
2. **Post-Pilot Enhancements:** Review photo moderation (`FR-074`), date-specific menu publication (`FR-019`), rider payout ledger & COD cash reconciliation (`OQ-009`), and effective-dated rate rules / recurring kitchen platform fee plans (`FR-081`, `FR-086`).

---

## 6. Local Dev Accounts (`scripts/seed_dev.py`)

| Role | Phone | Password | Notes |
| :--- | :--- | :--- | :--- |
| Admin | `9000000001` | `AdminPass123!` | Platform Admin |
| Support | `9000000002` | `Support123!` | Kavitha Support |
| Customer | `9845023190` | `Customer123!` | Ananya Deshmukh |
| Kitchen | `9880144512` | `Kitchen123!` | Meenakshi's Dakshin Rasoi (Indiranagar, 4 verified docs) |
| Delivery | `9741288320` | `Delivery123!` | Vikram Nair (online in Indiranagar) |