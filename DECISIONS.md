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
- **Decision:** Store all `DateTime(timezone=True)` columns in UTC (`datetime.now(timezone.utc)`). Centralize all Indian date/clock calculations in `app/domain/geo.py` (`ist_now()`, `ist_today()`, `Asia/Kolkata`) and stamp `orders.service_date` in IST.
- **Consequences:** Eliminates midnight UTC/IST capacity drift and client-clock tampering. Both request handlers and background workers check deadlines against server UTC.

---

### ADR-003: Earned-on-Delivery Subscription Accounting & Ledger Idempotency Keys
- **Status:** Accepted (Supersedes upfront `FULL_PLAN` kitchen credit from Slice 4)
- **Context:** Crediting a kitchen 100% upfront when a customer bought a 20–31 day `FULL_PLAN` subscription allowed immediate payout settlement of unearned funds, creating counterparty clawback risk and negative kitchen balances upon subsequent skips, misses, or cancellations.
- **Decision:** Activate `FULL_PLAN` subscriptions in `webhooks.py` without posting a kitchen ledger credit. Credit the kitchen `1/N` per meal only upon `DELIVERED` (or explicit no-refund closure) via `app/domain/ledger.py`, protected by a unique `kitchen_ledger_entries.idempotency_key`.
- **Consequences:** Aligns with `FR-085` (commission tied to completed orders), eliminates unearned payout risk, guarantees zero negative clawbacks on cancellation, and simplifies skip/miss/cancel reconciliation.

---

### ADR-004: Postgres-as-Outbox for Refunds & Push Notifications
- **Status:** Accepted
- **Context:** Enqueuing `arq` jobs (`process_refund`, `deliver_push_notification`) after `db.commit()` avoids uncommitted-read races, but a Redis outage between commit and enqueue would strand `INITIATED` refunds or `QUEUED` notifications indefinitely.
- **Decision:** Instead of introducing a separate generic `outbox_events` table, treat `refunds` (`status = 'initiated'`) and `notifications` (`push_eligible = true AND delivery_status = 'queued'`) as durable Postgres outboxes. Add `attempt_count` and `next_retry_at` columns and sweep stuck records older than 15 seconds inside `sweep_overdue_timers` (capped at `MAX_OUTBOX_ATTEMPTS = 5`).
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

### ADR-006: Fail-Closed Operating Schedules & Slot-Windowed Subscription Auto-Dispatch
- **Status:** Accepted
- **Context:** Early implementations failed open on unparseable `operating_hours` or empty `operating_days`, and fired subscription auto-dispatch right after midnight IST—causing overnight acceptance timeouts and automatic kitchen suspensions when `subscription_auto_confirm = false`.
- **Decision:**
  1. Validate `operating_hours` (`HH:MM AM - HH:MM PM` or `HH:MM - HH:MM`, distinct start/end) and non-empty `operating_days` (`Mon`..`Sun`) on write, and fail closed at runtime.
  2. Auto-dispatch due subscription meals only inside `[slot_time - subscription_dispatch_lead_minutes, slot_time + 60m]` IST (default 60-minute lead against `Breakfast 08:00`, `Lunch 12:30`, `Snacks 16:30`, `Dinner 19:30`), and only when the kitchen is approved, active, open, FSSAI-valid, and within operating days/hours.
  3. Subscription acceptance timeouts in manual-accept mode refund the customer and reconcile the fulfilment without creating a `KitchenIncident`.
- **Consequences:** Prevents midnight alert storms and unfair kitchen reliability penalties while guaranteeing paid meals are materialized on time.

---

### ADR-007: Authoritative FSSAI Compliance & No Unverified Backfills
- **Status:** Accepted (Supersedes synthetic 90-day FSSAI backfill from Patch 8)
- **Context:** Allowing kitchen owners to submit `fssai_valid_until` on draft creation (or fabricating a `+90 days` date during migration) risked keeping unverified or expired kitchens orderable (`NFR-018`).
- **Decision:** Remove `fssai_valid_until` from `KitchenCreateRequest`, require `valid_until` on `fssai_licence` document uploads, always overwrite `kitchen.fssai_valid_until` from the verified FSSAI document on approval, and route approved kitchens lacking verified proof to `GET /admin/kitchens/compliance-review` + audited `PATCH /admin/kitchens/{id}/fssai`.
- **Consequences:** Zero unverified compliance grace windows; full audit trail for every FSSAI update and compliance flag.

---

### ADR-008: Strict Location Privacy (`INT-004`) & Audited Document Access (`FR-012`)
- **Status:** Accepted
- **Context:** Doorstep addresses, GPS coordinates, and KYC/FSSAI scans are sensitive PII that must only be visible when operationally required.
- **Decision:**
  1. Redact `delivery_address_snapshot` to `{area, city, pincode}` for kitchens, unassigned riders, and riders once an order leaves active delivery (`partner_assigned` / `picked_up`).
  2. Strip `file_key` and `document_number` from `GET /admin/kitchen-applications` queue responses; expose them only via `GET /admin/kitchen-applications/{id}/documents`, which writes an `audit_logs` record on every read.
- **Consequences:** Satisfies `INT-004`, `FR-012`, and `NFR-017` by default across all list and detail views.

---

### ADR-009: Thin Provider Adapter Boundary (Pending Implementation)
- **Status:** Proposed (Next milestone after CI/hardening)
- **Context:** UPI gateway, refunds, push notifications, and object storage are currently dev stubs.
- **Decision:** Introduce thin Python `Protocol` interfaces (`PaymentProvider`, `PushProvider`, `StorageProvider`) toggled via environment settings (`dev` vs `razorpay`/`cashfree`, `expo`/`fcm`, `s3`/`r2`) so all automated tests stay fast and offline while staging/production use real rails.

---

## 2. SRS Open Decisions Register (`OQ-001`–`OQ-020`)

| OQ ID | Topic | Codebase Default / Implementation | Sign-Off Status |
| :--- | :--- | :--- | :--- |
| `OQ-001` | Kitchen prep start trigger | Hard-gated until UPI verified or COD selected (`FR-094`, `BR-026`). | **Resolved in SRS v1.1** |
| `OQ-002` | 5-min UPI expiry outcome | Auto-cancels order, marks payment `expired`, releases kitchen capacity. | Implemented default — **needs stakeholder sign-off** |
| `OQ-003` | Subscription billing, skips & pauses | Skip immediately refunds prepaid meal (`1/N` or per-meal, no cut-off time yet); pause holds plan capacity and extends elapsed paused days forward on resume; cancel refunds remaining unserved meals. | Implemented default — **needs cut-off & policy sign-off** |
| `OQ-004` | Subscription meal acceptance | Configurable via `PlatformConfig.subscription_auto_confirm` (default `true`); manual-accept (`false`) skips double payment and does not log kitchen incidents on timeout. | Implemented configurable — **needs ops sign-off** |
| `OQ-005` | Kitchen platform subscription | One-off admin platform-fee ledger charges supported (`FR-086`); recurring fee plans/tiers pending. | Pending finance sign-off |
| `OQ-006` | Commission rules | Single `PlatformConfig.commission_rate` (default `12%`) snapshotted on orders; effective-dated rules & GST treatment pending. | Pending finance sign-off |
| `OQ-007` | Delivery fee rules | Straight-line Haversine distance (`base + per_km * km`) per locality; road-routing API pending. | Pending ops sign-off |
| `OQ-008` | Kitchen payouts | Manual admin settlement (`POST /ledger/admin/settle-payout`) with unique `provider_reference`; cadence/automated bank transfers pending. | Pending finance sign-off |
| `OQ-009` | Delivery partner settlement | Per-offer payout (`delivery_base_payout + distance * delivery_per_km_payout`) recorded on `DeliveryOffer`; partner payout ledger & COD cash reconciliation pending. | Pending ops sign-off |
| `OQ-010` | Partner offer timeout & retries | Configurable via `delivery_offer_seconds` (default `60s`) and `max_delivery_offer_attempts` (default `3`, excluding accepted offers from later-suspended riders). | Implemented configurable — **needs ops sign-off** |
| `OQ-011` | Delay thresholds | Multiple ETA revisions allowed with customer notifications; customer delay-cancellation remains disabled (`FR-041`). | Pending ops sign-off |
| `OQ-012` | Subscription meal slots | Standard taxonomy defaults (`Breakfast 08:00`, `Lunch 12:30`, `Snacks 16:30`, `Dinner 19:30` IST) + configurable `subscription_dispatch_lead_minutes` (default `60`). | Implemented default — **needs product sign-off** |
| `OQ-013` | Auth & identity method | Phone + Argon2 password + HS256 JWT; phone OTP, rate limiting, and refresh/revocation tokens pending. | Pending security/product sign-off |
| `OQ-014` | Supported OS & accessibility | Client/portal concern; WCAG 2.2 AA target tracked in `docs/STANDARDS_AND_GATES.md`. | Pending QA sign-off |
| `OQ-015` | Initial locality boundaries | Locality center + radius in `localities` table; kitchen coordinates validated within locality radius on draft creation. | Implemented — **needs pilot geo config** |
| `OQ-016` | Scale targets | Sized for 20–50 kitchens; load-test profile pending. | Pending engineering/product sign-off |
| `OQ-017` | Regulatory / FSSAI model | Mandatory FSSAI doc verification, authoritative expiry enforcement, public display, and admin compliance review queue implemented. | Pending legal sign-off |
| `OQ-018` | COD limits & abuse controls | Configurable via `PlatformConfig`: `max_cod_amount=500`, `cod_require_prepaid_first_order=true`, `cod_max_failed_before_suspend=2`, `cod_suspension_days=14`. | Implemented configurable — **needs ops sign-off** |
| `OQ-019` | Customer-fault undeliverable | Default: no automatic refund on `customer` fault (kitchen earns meal credit); Support can issue an audited post-attribution exception refund via `POST /operations/orders/{id}/dispute-refund` (`FR-071`). | Implemented with Support override — **needs legal/ops sign-off** |
| `OQ-020` | Kitchen reliability penalties | Configurable rolling window (`incident_window_days=30`), `warn_limit=1`, `suspend_limit=3`, reset via `penalty_reset_at` on admin reinstatement. | Implemented configurable — **needs ops sign-off** |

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
| **Patch 10** | `f6a7b8c9d0e1` | Authoritative FSSAI overwrite on approval, **earned-on-delivery** subscription ledger with unique `idempotency_key`, Postgres-as-outbox sweep for stuck refunds/pushes, active-only rider address privacy, retried-offer 500 fix, suspended-kitchen accept block, `is_veg` on plans, partial unique index on active partner, null-PATCH guards, `POST /orders/quote`, address edit/delete, Support `dispute-refund`. | **30 passed** |