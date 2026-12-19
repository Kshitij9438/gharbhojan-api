# DECISIONS.md — Technical Decisions, ADRs & Iteration Log

> **Purpose:** Record *why* key architectural, financial, and operational choices were made in `gharbhojan-api`, track implemented defaults for SRS Open Decisions (`OQ-001`–`OQ-020`), and maintain a chronological iteration log across migrations and patches.  
> **Rule:** Never silently reverse a recorded ADR. Add a new ADR superseding the old one and link the corresponding Alembic revision and tests.

---

## 1. Architecture Decision Records (ADRs)

### ADR-001: Modular Async Monolith (`FastAPI` + `PostgreSQL` + `Redis` + `arq`)
- **Status:** Accepted
- **Context:** Pilot scope targets 1–2 localities and 20–50 home kitchens with strict transactional guarantees across orders, payments, subscriptions, delivery assignments, and kitchen ledgers.
- **Decision:** Run a single async FastAPI API service and a single `arq` Redis worker sharing PostgreSQL 16. Reject Celery (sync-first overhead), Kafka, microservices, Kubernetes, PostGIS, and WebSockets for the pilot phase.
- **Consequences:** Single-transaction ACID guarantees across state transitions and audit logs; zero distributed-transaction complexity; low operational overhead. Revisit PostGIS/WebSockets only when multi-city scale or continuous live rider tracking demands it.

---

### ADR-002: UTC Storage with IST (`Asia/Kolkata`) Business Calendars & Server Clocks
- **Status:** Accepted
- **Context:** SRS `NFR-004` and §5.2 mandate server-authoritative timers (2-minute kitchen acceptance, 5-minute UPI payment window) with no reliance on client clocks, while daily order capacities, operating hours, meal slots, and FSSAI expiry dates follow Indian local dates.
- **Decision:** Store all `DateTime(timezone=True)` columns in UTC (`datetime.now(UTC)`). Centralize all Indian date/clock calculations in `app/domain/geo.py` (`ist_now()`, `ist_today()`, `Asia/Kolkata`) and stamp `orders.service_date` in IST.
- **Consequences:** Eliminates midnight UTC/IST capacity drift and client-clock tampering. Both request handlers and background workers check deadlines against server UTC.

---

### ADR-003: Earned-on-Delivery Subscription Accounting & Ledger Idempotency Keys
- **Status:** Accepted (Supersedes upfront `FULL_PLAN` kitchen credit from Slice 4)
- **Context:** Crediting a kitchen 100% upfront when a customer bought a 20–31 day `FULL_PLAN` subscription allowed immediate payout settlement of unearned funds, creating counterparty clawback risk and negative kitchen balances upon subsequent skips, misses, or cancellations.
- **Decision:** Activate `FULL_PLAN` subscriptions in `webhooks.py` without posting a kitchen ledger credit. Credit the kitchen `1/N` per meal only upon `DELIVERED` (or explicit no-refund closure) via `app/domain/ledger.py`, protected by a unique `kitchen_ledger_entries.idempotency_key`. Patch 11 (`a7b8c9d0e1f2`) adds an idempotent data migration reversing unearned portions of any legacy pre-Patch-10 upfront credits (`legacy_sub_unearned_reversal:<ledger_id>`).
- **Consequences:** Aligns with `FR-085` (commission tied to completed orders), eliminates unearned payout risk, guarantees zero negative clawbacks on cancellation, and safely migrates existing staging/production databases.

---

### ADR-004: Postgres-as-Outbox for Refunds & Push Notifications
- **Status:** Accepted
- **Context:** Enqueuing `arq` jobs (`process_refund`, `deliver_push_notification`) after `db.commit()` avoids uncommitted-read races, but a Redis outage between commit and enqueue would strand `INITIATED` refunds or `QUEUED` notifications indefinitely.
- **Decision:** Instead of introducing a separate generic `outbox_events` table, treat `refunds` (`status = 'initiated'`) and `notifications` (`push_eligible = true AND delivery_status = 'queued'`) as durable Postgres outboxes. Add `attempt_count` and `next_retry_at` columns and sweep stuck records older than 15 seconds inside `sweep_overdue_timers` (capped at `MAX_OUTBOX_ATTEMPTS = 5`). Delivery offer timeout jobs are likewise collected as `DeferredJob` tuples and enqueued strictly after `db.commit()`.
- **Consequences:** Achieves transactional outbox durability with minimal schema surface and reuses the existing 1-minute safety-net cron.

---

### ADR-005: Database-Enforced Financial & Concurrency Invariants
- **Status:** Accepted
- **Context:** Application-level checks alone cannot prevent race conditions on concurrent rider accepts, polymorphic payment/refund target corruption, or cross-request subscription lock deadlocks.
- **Decision:**
  1. Enforce polymorphic XOR targets via PostgreSQL check constraints (`ck_payment_exactly_one_target`, `ck_refund_exactly_one_target`) so every payment/refund links to *exactly one* of `order_id`, `subscription_id`, or `fulfilment_id`.
  2. Replace `UNIQUE (order_id)` on `delivery_assignments` with two partial unique indexes:
     - `uq_delivery_assignments_active_order` (`WHERE failed_at IS NULL`) to preserve historical failed assignments on reassignment.
     - `uq_delivery_assignments_active_partner` (`WHERE delivered_at IS NULL AND failed_at IS NULL`) to block concurrent double-accepts.
  3. Standardize row-lock acquisition order to `CustomerSubscription` → `SubscriptionFulfilment` across all routers and workers.
- **Consequences:** Impossible to double-assign a rider, corrupt financial target references, lose suspension assignment history, or deadlock subscription payment/dispatch paths.

---

### ADR-006: Fail-Closed Operating Schedules, Validated Meal Slots & Slot-Windowed Auto-Dispatch
- **Status:** Accepted
- **Context:** Early implementations failed open on unparseable `operating_hours` or empty `operating_days`, accepted free-text meal slot names (`"Brunch"`) that never matched auto-dispatch timing, and fired subscription auto-dispatch right after midnight IST.
- **Decision:**
  1. Validate `operating_hours` (`HH:MM AM - HH:MM PM` or `HH:MM - HH:MM`, distinct start/end), non-empty `operating_days` (`Mon`..`Sun`), and `meal_slots` / `slots` (must match `Breakfast`/`Lunch`/`Snacks`/`Dinner` or include a parseable clock time like `"Brunch 11:00 AM"`) on write, and fail closed at runtime.
  2. Auto-dispatch due subscription meals only inside `[slot_time - subscription_dispatch_lead_minutes, slot_time + 60m]` IST, and only when the kitchen is approved, active, open, FSSAI-valid, and within operating days/hours. Manual dispatch likewise requires `kitchen.is_open == True`.
  3. Subscription acceptance timeouts in manual-accept mode refund the customer and reconcile the fulfilment without creating a `KitchenIncident`.
- **Consequences:** Eliminates silent missed-meal refunds from unscheduled custom slots, prevents midnight alert storms, and keeps manual and automated dispatch eligibility aligned.

---

### ADR-007: Authoritative FSSAI Compliance & No Unverified Backfills
- **Status:** Accepted (Supersedes synthetic 90-day FSSAI backfill from Patch 8)
- **Context:** Allowing kitchen owners to submit `fssai_valid_until` on draft creation (or fabricating a `+90 days` date during migration) risked keeping unverified or expired kitchens orderable (`NFR-018`).
- **Decision:** Remove `fssai_valid_until` from `KitchenCreateRequest`, require `valid_until` on `fssai_licence` document uploads, always overwrite `kitchen.fssai_valid_until` from the verified FSSAI document on approval, sync any mismatched pre-Patch-10 dates in Patch 11 (respecting audited admin renewals), and route approved kitchens lacking verified proof to `GET /admin/kitchens/compliance-review` + audited `PATCH /admin/kitchens/{id}/fssai`.
- **Consequences:** Zero unverified compliance grace windows; full audit trail for every FSSAI update and compliance flag.

---

### ADR-008: Strict Location Privacy (`INT-004`) & Audited Document Access (`FR-012`)
- **Status:** Accepted
- **Context:** Doorstep addresses, GPS coordinates, and KYC/FSSAI scans are sensitive PII that must only be visible when operationally required.
- **Decision:**
  1. Redact `delivery_address_snapshot` to `{area, city, pincode}` for kitchens, unassigned riders, and riders once an order leaves active delivery (`partner_assigned` / `picked_up`).
  2. Strip `file_key` and `document_number` from `GET /admin/kitchen-applications` queue responses; expose them (plus short-lived signed `download_url`) only via `GET /admin/kitchen-applications/{id}/documents`, which writes an `audit_logs` record on every read.
- **Consequences:** Satisfies `INT-004`, `FR-012`, and `NFR-017` by default across all list and detail views.

---

### ADR-009: Thin Env-Driven Provider Adapter Boundary (`app/integrations/`)
- **Status:** Accepted (Track 1 — merged on `main` @ `f8336e5`; no Alembic migration required)
- **Context:** Core routers and workers previously hardcoded dev stubs for UPI payments, refunds, push notifications, file keys, and straight-line distance, making real-provider rollout invasive and preventing tests from exercising real HTTP error/retry paths.
- **Decision:** Introduce thin Python `Protocol` boundaries in `app/integrations/` (`PaymentProvider`, `PushProvider`, `SmsProvider`, `StorageProvider`, `RoutingProvider`), resolved from `Settings` with fail-fast startup credential validation and `set_providers()`/`reset_providers()` test hooks:
  1. **Payments (`PAYMENT_PROVIDER=dev|razorpay`):** `DevPaymentProvider` default; `RazorpayPaymentProvider` implements `/v1/orders`, captured-payment lookup, `/v1/payments/{id}/refund`, and `X-Razorpay-Signature` HMAC webhooks. `process_refund` applies exponential backoff (`30s → 120s → 600s → 1800s`, max 5 attempts) on retryable `ProviderError` and marks `FAILED` + alerts all active admins on permanent failure or exhausted retries.
  2. **Push (`PUSH_PROVIDER=dev|expo`):** `DevPushProvider` default; `ExpoPushProvider` calls Expo Push API v2. `deliver_push_notification` automatically deactivates `DeviceNotRegistered` tokens (`is_active = False`) and schedules outbox backoff on transient 429/5xx/network errors.
  3. **Storage (`STORAGE_PROVIDER=dev|s3`):** `DevStorageProvider` default; `S3SigV4StorageProvider` generates pure-Python AWS SigV4 presigned `PUT`/`GET` URLs (zero `boto3` dependency) compatible with Cloudflare R2, AWS S3, and MinIO. Exposed via `POST /api/v1/uploads/presign` (RBAC + MIME + size ceiling + server-owned `private/` vs `public/` prefixes) and signed `download_url` on the audited admin document endpoint.
  4. **Routing (`ROUTING_PROVIDER=haversine|google|osrm`):** Keep home-screen discovery (`GET /customer/kitchens`) on free offline Haversine. Use `RoutingProvider` on `POST /orders/quote`, `POST /orders` (invoked *before* acquiring the `Kitchen` `FOR UPDATE` lock), and `GET /orders/{id}/tracking`, wrapped in `FallbackRoutingProvider` with a strict `ROUTING_TIMEOUT_SECONDS=2.0` timeout that automatically falls back to Haversine so checkout and tracking never stall.
  5. **SMS (`SMS_PROVIDER=dev|msg91`, added in `ADR-013`):** `DevSmsProvider` default; `Msg91SmsProvider` calls MSG91 Flow API v5 with normalized Indian mobile numbers (`91XXXXXXXXXX`) for DLT-compliant OTP delivery.
- **Consequences:** All tests stay fast and 100% offline with full HTTP mock coverage of every live adapter, failure retry, token deactivation, and fallback path; staging and production switch to live rails purely through `.env`.

---

### ADR-010: Pause Expiry Cap, Kitchen Suspension In-Flight Policy & Double-Cap Refund Safety
- **Status:** Accepted (Patch 11)
- **Context:** Paused subscriptions could hold plan capacity and prepaid funds indefinitely; suspending a kitchen left in-flight orders unaddressed; ordinary paid orders force-cancelled with `issue_refund=false` or attributed to `customer` fault stranded funds; and unattributed undeliverable disputes or repeated `FULL_PLAN` disputes risked double refunds or pool drain.
- **Decision:**
  1. **Bounded Pause:** Track `customer_subscriptions.paused_at` and `platform_config.max_subscription_pause_days` (default `30`). Block pausing when zero undispatched upcoming meals exist (`409`). Auto-cancel stale paused plans in `expire_paused_subscriptions` (and synchronously on late resume), freeing capacity and issuing capped pro-rata refunds.
  2. **Kitchen Suspension Policy:** Guard `kitchen/prepare` and `kitchen/ready` with active + FSSAI checks (`403`). On kitchen suspension (direct, via owner suspension, or via reliability auto-suspend), automatically cancel and refund all pre-pickup orders (`waiting_acceptance`, `payment_pending`, `payment_confirmed`, `preparing`), while keeping packed/in-transit orders (`ready_for_pickup`, `partner_assigned`, `picked_up`) intact and alerting admins.
  3. **No Stranded Funds:** Ordinary paid UPI orders force-cancelled with `issue_refund=false` or marked `UNDELIVERABLE` with `fault_attribution="customer"` credit the kitchen via `credit_order_delivery` (reversible on subsequent goodwill dispute refunds with `debit_kitchen=true`) and record `kitchen_credited: true` in audit logs.
  4. **Double-Cap Refunds:** Require `UndeliverableResolution` before `dispute-refund` on `UNDELIVERABLE` orders, enforce both payment-level (`remaining_refundable_amount`) and per-target (`remaining_target_refundable_amount`) caps across every refund path, and compute `FULL_PLAN` dispute ledger reversals against the `1/N` meal share.
- **Consequences:** Closes all remaining accounting, refund-cap, and suspension edge cases before live payment rollout.

---

### ADR-011: Production Perimeter Hardening (Postgres Idempotency, Redis Sliding-Window Rate Limiting, Env CORS/Docs & JSON Logging)
- **Status:** Accepted (Track 2 — merged on `main` @ `899f763`; Alembic revision `b8c9d0e1f2a3`)
- **Context:** Exposing the API over public HTTPS requires duplicate-submission protection on flaky mobile networks, brute-force/flood throttling, environment-driven CORS and OpenAPI visibility, and traceable structured logs without adding external dependencies.
- **Decision:**
  1. **Durable Postgres `Idempotency-Key`:** Store scoped `(user_id, endpoint, key)` records with SHA-256 request-body hashes and serialized JSON responses in `idempotency_keys` (survives Redis restarts, consistent with `ADR-004`). Enabled on `POST /api/v1/orders` and `POST /api/v1/subscriptions`. Identical retries replay the original `201` response with `X-Idempotency-Replayed: true` without creating duplicate rows or `arq` jobs; mismatched payloads or concurrent in-progress requests return `409`; expired records (`IDEMPOTENCY_TTL_HOURS=24`) are purged inside `sweep_overdue_timers`.
  2. **Redis `ZSET` Sliding-Window Rate Limiting:** Enforce per-minute sliding windows in `perimeter_middleware` across three buckets: `auth` (`POST /auth/login`, `/register`, `/otp/request`, `/otp/verify`, `/refresh` by IP), `orders` (`POST /orders`, `/subscriptions` by authenticated user ID or IP), and `webhooks` (`POST /webhooks/upi` by IP). Exceeded limits return `429` with `Retry-After`, `X-RateLimit-Limit`, and `X-RateLimit-Remaining`. Transient Redis errors fail open with a warning log so checkout/login never hard-crash.
  3. **Production Runtime Hardening:** Refactor `app/main.py` around `create_app(cfg)`. Reject `CORS_ORIGINS=*` when `APP_ENV=production`; auto-disable `/docs`, `/redoc`, and `/openapi.json` in `production` unless `ENABLE_DOCS=true`; attach `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, and `Referrer-Policy: no-referrer` to every response.
  4. **Structured JSON Logging & `X-Request-ID`:** Sanitize incoming `X-Request-ID` (or mint UUID4 hex), bind it via `contextvars` across request and domain logs, echo `X-Request-ID` on every response, emit single-line JSON access logs (`LOG_FORMAT=json`), and initialize the same formatter on `arq` worker startup.
- **Consequences:** Public HTTPS perimeter is hardened with zero new runtime dependencies; all integration tests run deterministically using `FakeRedis` and real Postgres.

---

### ADR-012: Pilot SRS Completion (Combined Capacity, Plan Lifecycle, Meal Reminders & Polling-Based Live Tracking)
- **Status:** Accepted (Track 3 — merged on `main` @ `37b4bd7`; no Alembic migration required)
- **Context:** Four pilot SRS gaps remained: subscription meals could overrun a kitchen's `daily_capacity` (`FR-017`), kitchens could not edit or deactivate subscription plans (`FR-052`), customers received no upcoming-meal reminders (`FR-056`), and customers had no live rider location/ETA view during active delivery (`FR-063`).
- **Decision:**
  1. **Combined Daily Capacity (`FR-017`):** Centralize per-kitchen load calculation in `app/domain/capacity.py` (`count_kitchen_daily_load`) counting active `Order` rows plus undispatched `SubscriptionFulfilment` rows (`order_id IS NULL`, `status IN (scheduled, paused)`, `CustomerSubscription.status IN (active, paused)`). Applied in `POST /orders/quote` and `POST /orders`, and batched in `GET /customer/kitchens` (zero N+1 queries, zero double-counting once dispatched).
  2. **Plan Edit & Soft-Deactivate (`FR-052`):** Add `PATCH /subscriptions/plans/{id}` (`SubscriptionPlanUpdate` with null-PATCH guards and kitchen `meal_slots`/`operating_days` checks) and `DELETE /subscriptions/plans/{id}` (`204`, sets `is_active = False` without affecting existing subscribers).
  3. **Upcoming-Meal Reminders (`FR-056`):** Add `send_upcoming_meal_reminders` in `app/workers/tasks.py` (invoked before `auto_dispatch_due_fulfilments` inside `sweep_overdue_timers`). Deduplicates per fulfilment via `Notification(entity_type="subscription_reminder", entity_id=str(fulfilment.id))`, prompts unpaid `per_meal` customers to pay, and uses `is_transactional=False` so `User.subscription_reminders` opt-outs are honored.
  4. **Polling-Based Live Rider Tracking (`FR-063`):** Avoid WebSockets at pilot scale (`ADR-001`). Add `POST /delivery/location` for lightweight rider GPS pings and `GET /orders/{id}/tracking` returning live coordinates and routed ETA (`get_routing_provider()`) strictly during `partner_assigned` (to kitchen) and `picked_up` (to customer). Returns `tracking_active: false` with `null` coordinates once delivered/inactive, and blocks `kitchen` accounts (`403`).
- **Consequences:** Closes all four pilot SRS gaps with zero new dependencies and zero schema migrations while preserving `ADR-001` simplicity and `INT-004` privacy boundaries.

---

### ADR-013: Phone-Based OTP Authentication & Rotating Refresh Tokens (`OQ-013`)
- **Status:** Accepted (Track 4 — Alembic revision `c9d0e1f2a3b4`)
- **Context:** Relying solely on phone + password registration allowed unverified phone claims, and 24-hour stateless JWTs lacked server-side session revocation on logout or account compromise.
- **Decision:**
  1. **Phone OTP Verification (`POST /auth/otp/request`, `POST /auth/otp/verify`):** Generate 6-digit OTPs via `secrets.randbelow` and persist only `HMAC-SHA256(jwt_secret, "otp:{phone}:{purpose}:{otp}")` in `otp_challenges` (5-min TTL, 30s per-phone resend cooldown returning `429` + `Retry-After`, max 5 attempts, single-use consumption under `FOR UPDATE`). Successful verification stamps `users.phone_verified_at`, auto-registers `customer` or `kitchen` accounts when `purpose=register` (blocking staff roles with `403`), and rejects non-active accounts (`403`).
  2. **SMS Adapter (`app/integrations/sms.py`):** Add `SmsProvider` protocol with `DevSmsProvider` (offline default) and `Msg91SmsProvider` (MSG91 Flow API v5 over `httpx` with Indian mobile normalization and fail-fast startup credential validation).
  3. **Rotating Refresh Tokens (`POST /auth/refresh`, `POST /auth/logout`):** Issue opaque 256-bit refresh tokens stored solely as `SHA-256` hashes in `refresh_tokens` (30-day TTL) across password login/register and OTP verify. Refreshing rotates the token and links `replaced_by_token_id`; replaying a previously revoked/rotated token triggers reuse detection and revokes every active session for that user. Admin user suspension/deactivation cascades to revoke all active refresh tokens (audited).
  4. **Perimeter & Cleanup:** Extend the Redis `auth` rate-limit bucket to cover `/otp/request`, `/otp/verify`, and `/refresh`, and purge expired `otp_challenges` and `refresh_tokens` inside `sweep_overdue_timers`.
- **Consequences:** Closes `OQ-013` with zero new runtime dependencies while keeping existing password login/register routes intact for staff accounts and backward compatibility.

---

## 2. SRS Open Decisions Register (`OQ-001`–`OQ-020`)

| OQ ID | Topic | Codebase Default / Implementation | Sign-Off Status |
| :--- | :--- | :--- | :--- |
| `OQ-001` | Kitchen prep start trigger | Hard-gated until UPI verified or COD selected (`FR-094`, `BR-026`). | **Resolved in SRS v1.1** |
| `OQ-002` | 5-min UPI expiry outcome | Auto-cancels order, marks payment `expired`, releases kitchen capacity. | Implemented default — **needs stakeholder sign-off** |
| `OQ-003` | Subscription billing, skips & pauses | Skip immediately refunds prepaid meal (`1/N` or per-meal, no cut-off time yet); pause requires ≥1 undispatched upcoming meal, holds plan capacity up to `max_subscription_pause_days` (default `30d`), extends elapsed paused days forward on resume, and auto-cancels with pro-rata refund on pause expiry; cancel refunds remaining unserved meals. | Implemented configurable — **needs cut-off & policy sign-off** |
| `OQ-004` | Subscription meal acceptance | Configurable via `PlatformConfig.subscription_auto_confirm` (default `true`); manual-accept (`false`) skips double payment and does not log kitchen incidents on timeout. | Implemented configurable — **needs ops sign-off** |
| `OQ-005` | Kitchen platform subscription | One-off admin platform-fee ledger charges supported (`FR-086`); recurring fee plans/tiers pending. | Pending finance sign-off |
| `OQ-006` | Commission rules | Single `PlatformConfig.commission_rate` (default `12%`) snapshotted on orders; effective-dated rules & GST treatment pending. | Pending finance sign-off |
| `OQ-007` | Delivery fee rules | Discovery uses offline Haversine; `POST /orders/quote`, `POST /orders`, and `GET /orders/{id}/tracking` support configurable `RoutingProvider` (`haversine`, `google`, `osrm`) with 2s Haversine fallback (`base + per_km * km`). | Implemented configurable (`ADR-009`) — **needs ops sign-off** |
| `OQ-008` | Kitchen payouts | Manual admin settlement (`POST /ledger/admin/settle-payout`) with unique `provider_reference` (`409` on duplicate); cadence/automated bank transfers pending. | Pending finance sign-off |
| `OQ-009` | Delivery partner settlement | Per-offer payout (`delivery_base_payout + distance * delivery_per_km_payout`) recorded on `DeliveryOffer`; partner payout ledger & COD cash reconciliation pending. | Pending ops sign-off |
| `OQ-010` | Partner offer timeout & retries | Configurable via `delivery_offer_seconds` (default `60s`) and `max_delivery_offer_attempts` (default `3`, excluding accepted offers from later-suspended riders). | Implemented configurable — **needs ops sign-off** |
| `OQ-011` | Delay thresholds | Multiple ETA revisions allowed with customer notifications; customer delay-cancellation remains disabled (`FR-041`). | Pending ops sign-off |
| `OQ-012` | Subscription meal slots | Standard taxonomy defaults (`Breakfast 08:00`, `Lunch 12:30`, `Snacks 16:30`, `Dinner 19:30` IST) or custom slots with explicit clock time (enforced on write) + configurable `subscription_dispatch_lead_minutes` (default `60`). | Implemented default — **needs product sign-off** |
| `OQ-013` | Auth & identity method | Phone OTP (`POST /auth/otp/request`, `/otp/verify` via `dev`/`msg91`) + Argon2 password fallback + HS256 JWT + SHA-256 rotating refresh tokens (`POST /auth/refresh`, `/logout`, reuse detection, admin suspension cascade) + Redis sliding-window rate limiting (`ADR-011`, `ADR-013`). | Implemented (`ADR-013`) — **needs DLT template approval** |
| `OQ-014` | Supported OS & accessibility | Client/portal concern; WCAG 2.2 AA target tracked in `docs/STANDARDS_AND_GATES.md`. | Pending QA sign-off |
| `OQ-015` | Initial locality boundaries | Locality center + radius in `localities` table; kitchen coordinates validated within locality radius on draft creation. | Implemented — **needs pilot geo config** |
| `OQ-016` | Scale targets | Sized for 20–50 kitchens; load-test profile pending. | Pending engineering/product sign-off |
| `OQ-017` | Regulatory / FSSAI model | Mandatory FSSAI doc verification, authoritative expiry enforcement, public display, and admin compliance review queue implemented. | Pending legal sign-off |
| `OQ-018` | COD limits & abuse controls | Configurable via `PlatformConfig`: `max_cod_amount=500`, `cod_require_prepaid_first_order=true`, `cod_max_failed_before_suspend=2`, `cod_suspension_days=14`. | Implemented configurable — **needs ops sign-off** |
| `OQ-019` | Customer-fault undeliverable | Default: no automatic refund on `customer` fault (kitchen earns meal credit); Support can issue an audited post-attribution exception refund via `POST /operations/orders/{id}/dispute-refund` (`FR-071`, capped per order/meal, reversing kitchen credit if `debit_kitchen=true`). | Implemented with Support override — **needs legal/ops sign-off** |
| `OQ-020` | Kitchen reliability penalties | Configurable rolling window (`incident_window_days=30`), `warn_limit=1`, `suspend_limit=3`, reset via `penalty_reset_at` on admin reinstatement; auto-suspension cancels & refunds pre-pickup orders. | Implemented configurable — **needs ops sign-off** |

---

## 3. Iteration & Patch Log

| Milestone | Alembic Revision | Key Changes | Test Suite |
| :--- | :--- | :--- | :--- |
| **Slice 1** | `7160dcdf7751` | Users, RBAC, localities, kitchen onboarding, verification docs, menu items, audit logs. | Baseline |
| **Slice 2** | `d8673351f524` | Orders, immutable snapshots, order events, payments, refunds, `PlatformConfig`, COD safeguards. | Core order flow |
| **Slice 3** | `bbeab257c51e` | Delivery partner profiles, proximity offers, assignments, undeliverable fault attribution, kitchen incidents. | Delivery & reliability |
| **Slice 4** | `c3e7621d1d30` / `75c7bf4f98dd` | Daily/monthly subscriptions, fulfilments, reviews, support tickets, kitchen earnings ledger & payouts. | Subscriptions & ledger |
| **Patch 1** | `e420df590682` | Subscription UPI payment gate (`pending_payment`), async refund processing & timestamps. | — |
| **Patch 2** | `e56871dac93f` | IST `orders.service_date` and composite `(kitchen_id, service_date)` index for daily capacity. | — |
| **Patch 3** | `8e001d383215` | Persistent notifications, support ticket public/internal notes, configurable partner payout & COD suspension days. | — |
| **Patch 5** | `a1b2c3d4e5f6` | Per-meal subscription billing, push device tokens, notification delivery status tracking, DB XOR constraints on `payments` & `refunds`. | 15 passed |
| **Patch 6** | `b2c3d4e5f6a7` | Redacted document queue (closed leak), FSSAI expiry enforcement, rolling penalty decay + reset on reinstate, owner suspension cascade, manual assign guards, 1-min overdue cron sweep. | 19 passed |
| **Patch 7** | `c3d4e5f6a7b8` | Seeded default `PlatformConfig`, subscription fulfilment → real `Order` delivery leg, missed-meal cron refunds, dispatch retry + admin escalation, mid-delivery partner suspension handling, operating days/hours/slot rules. | 21 passed |
| **Patch 8** | `d4e5f6a7b8c9` | Shared failed-subscription-order reconciliation hook, manual-accept subscription fix, kitchen fulfilment list + auto-dispatch cron, partial unique index preserving assignment history, fail-closed operating hours, refund capping, `COMPLETED` subscription status. | 24 passed |
| **Patch 9** | `e5f6a7b8c9d0` | Slot-windowed auto-dispatch + non-penalized subscription timeouts, removed synthetic FSSAI backfill + added admin FSSAI compliance review queue, immediate skip refunds + pause forward-extension + paused capacity counting, per-meal UPI expiry, capped ledger reversals. | 27 passed |
| **Patch 10** | `f6a7b8c9d0e1` | Authoritative FSSAI overwrite on approval, **earned-on-delivery** subscription ledger with unique `idempotency_key`, Postgres-as-outbox sweep for stuck refunds/pushes, active-only rider address privacy, retried-offer 500 fix, suspended-kitchen accept block, `is_veg` on plans, partial unique index on active partner, null-PATCH guards, `POST /orders/quote`, address edit/delete, Support `dispute-refund`. | 30 passed |
| **Hygiene + CI** | `f6a7b8c9d0e1` | Blocked suspended/deactivated login (`403`), duplicate email/locality/payout `409` handling, editable-state doc upload guard, post-commit `DeferredJob` dispatch enqueueing, removed unused `src/` stub, wired GitHub Actions CI + `ruff`, `mypy`, `bandit`, `pip-audit`, `pytest-cov`. | 31 passed |
| **Patch 11** | `a7b8c9d0e1f2` | Required attribution before undeliverable dispute refunds + per-target refund caps across all refund paths, meal-slot taxonomy/clock validation, legacy upfront subscription ledger reversal & verified FSSAI doc sync migration (with live round-trip test), configurable `max_subscription_pause_days` + `paused_at` + empty-pause guard + `expire_paused_subscriptions`, ordinary paid no-refund `force-cancel` & customer-fault undeliverable kitchen credit, `prepare`/`ready` active+FSSAI guards + pre-pickup auto-cancel on kitchen suspension, `is_open` guard on manual dispatch, `1/N` dispute reversal ratio, isolated `total_refund_reversals`. | 36 passed |
| **Track 1 (`ADR-009`)** | `a7b8c9d0e1f2` *(no migration)* | Env-driven `Protocol` provider adapters (`app/integrations/`): Razorpay payments/refunds/webhooks, Expo Push with dead-token auto-deactivation, pure-Python S3 SigV4 presigned uploads/downloads (R2/S3/MinIO) + `POST /api/v1/uploads/presign`, Google Routes & OSRM road routing with 2s Haversine fallback, exponential-backoff outbox retries + admin refund-failure alerts, and fail-fast startup credential validation. | 40 passed |
| **Track 2 (`ADR-011`)** | `b8c9d0e1f2a3` | Durable Postgres `idempotency_keys` on `POST /orders` & `POST /subscriptions` with cron TTL purge, Redis `ZSET` sliding-window rate limiting (`auth`/`orders`/`webhooks`, fail-open on Redis error), env-driven `CORS_ORIGINS` & production `/docs` toggle, baseline security headers, and structured JSON logging with `X-Request-ID`. | 45 passed |
| **Track 3 (`ADR-012`)** | `b8c9d0e1f2a3` *(no migration)* | Combined kitchen `daily_capacity` counting undispatched subscription meals (`app/domain/capacity.py`, `FR-017`), subscription plan edit & soft-deactivate (`PATCH`/`DELETE /subscriptions/plans/{id}`, `FR-052`), deduplicated preference-respecting upcoming-meal reminders (`send_upcoming_meal_reminders`, `FR-056`), and live rider GPS ping (`POST /delivery/location`) + active-delivery tracking/ETA (`GET /orders/{id}/tracking`, `FR-063`). | 49 passed |
| **Track 4 (`ADR-013`)** | `c9d0e1f2a3b4` | Phone OTP auth (`POST /auth/otp/request`, `/otp/verify`) with HMAC-hashed `otp_challenges` and `SmsProvider` (`dev` / `msg91`), `users.phone_verified_at`, SHA-256 rotating `refresh_tokens` (`POST /auth/refresh`, `/logout`) with reuse detection and admin suspension cascade, extended Redis `auth` rate-limit bucket, and cron purge of expired OTPs & refresh tokens. | **53 passed** |