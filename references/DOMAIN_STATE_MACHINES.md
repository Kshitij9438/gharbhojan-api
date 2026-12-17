# DOMAIN_STATE_MACHINES.md — Verified Lifecycles, Timers & Concurrency

> **Verified Against:** `app/models/`, `app/domain/`, `app/api/v1/`, `app/workers/tasks.py` (Alembic head `a7b8c9d0e1f2`).

---

## 1. Order Lifecycle (`OrderStatus`)

### Valid Transitions

| From State | To State | Actor / Trigger | Guard & Side Effects |
| :--- | :--- | :--- | :--- |
| *(new)* | `waiting_acceptance` | Customer (`POST /orders`) or Subscription dispatch (`subscription_auto_confirm=false`) | Locks `Kitchen` row; enforces approved/active, FSSAI valid, operating days/hours/slots, radius, IST `service_date` daily capacity; sets `acceptance_deadline_at`; enqueues `expire_unaccepted_order`. |
| *(new)* | `payment_confirmed` | Subscription dispatch (`subscription_auto_confirm=true`) | Materializes paid (`full_plan` or paid/COD `per_meal`) fulfilment directly into `payment_confirmed` (requires `kitchen.is_open`). |
| `waiting_acceptance` | `cancelled` | Customer (`POST /orders/{id}/cancel`) | Allowed only before acceptance deadline; reconciles linked subscription fulfilment & refunds if applicable. |
| `waiting_acceptance` | `rejected` | Kitchen (`POST /orders/{id}/kitchen/reject`) or Worker (`expire_unaccepted_order`) | Reconciles linked subscription fulfilment & refunds. On timeout, logs `KitchenIncident(ACCEPTANCE_TIMEOUT)` for non-subscription orders only (if this auto-suspends kitchen, cancels & refunds other pre-pickup orders). |
| `waiting_acceptance` | `payment_pending` | Kitchen (`POST /orders/{id}/kitchen/accept`) | One-time orders only; requires active approved kitchen + valid FSSAI (`403` otherwise); sets `payment_deadline_at`; enqueues `expire_unpaid_order`. |
| `waiting_acceptance` | `payment_confirmed` | Kitchen (`POST /orders/{id}/kitchen/accept`) | Pre-paid subscription orders (manual-accept mode); skips second payment window (`payment_deadline_at = None`). |
| `payment_pending` | `payment_confirmed` | Customer (`POST /orders/{id}/payment/select` with `cod`) or Webhook (`POST /webhooks/upi` `succeeded`) | Verifies payment window open, COD eligibility or HMAC + exact amount. |
| `payment_pending` | `cancelled` | Worker (`expire_unpaid_order`) or Late Webhook / Select check | Marks `payment_status = expired`; late UPI webhook auto-queues full refund. |
| `payment_pending` / `payment_confirmed` / `preparing` | `cancelled` | Kitchen (`POST /orders/{id}/kitchen/cancel`) | Logs `KitchenIncident(POST_ACCEPTANCE_CANCEL)`; reconciles subscription or initiates capped full refund if UPI paid; if reliability threshold auto-suspends kitchen, cancels & refunds other pre-pickup orders. |
| `waiting_acceptance` / `payment_pending` / `payment_confirmed` / `preparing` | `cancelled` | Admin kitchen suspension (`POST /admin/kitchens/{id}/suspend?is_active=false`, owner suspension, or reliability auto-suspend) | `cancel_inflight_orders_on_kitchen_suspension` cancels & refunds all pre-pickup orders, expires pending payments, and reconciles linked subscriptions. Packed/in-transit orders (`ready_for_pickup`, `partner_assigned`, `picked_up`) stay intact and alert admins. |
| `payment_confirmed` | `preparing` | Kitchen (`POST /orders/{id}/kitchen/prepare`) | Hard-gated (`FR-094`) on payment confirmed or COD selected AND requires active approved kitchen + valid FSSAI (`403` otherwise). |
| `preparing` | `ready_for_pickup` | Kitchen (`POST /orders/{id}/kitchen/ready`) | Requires active approved kitchen + valid FSSAI (`403` otherwise); dispatches nearest eligible online idle partner via `dispatch_next_delivery_offer` (deferred timeout enqueued post-commit). |
| `ready_for_pickup` | `partner_assigned` | Delivery (`POST /delivery/offers/{id}/accept`) or Admin (`POST /operations/orders/{id}/manual-assign-partner`) | Creates active `DeliveryAssignment`; guarded by partial unique indexes on active order and active partner. |
| `partner_assigned` | `ready_for_pickup` | Admin (`PATCH /admin/users/{id}/status` suspending partner pre-pickup) | Marks assignment `failed_at` (preserving history) and re-queues dispatch post-commit. |
| `partner_assigned` | `picked_up` | Delivery (`POST /delivery/orders/{id}/pickup`) | Stamps `assignment.picked_up_at`. |
| `picked_up` | `delivered` | Delivery (`POST /delivery/orders/{id}/complete`) | Marks COD collected if applicable; posts idempotent earned ledger credit; marks linked fulfilment `delivered` and checks subscription completion; dispatches waiting orders post-commit if partner remains online. |
| `partner_assigned` / `picked_up` | `undeliverable` | Delivery (`POST /delivery/orders/{id}/undeliverable`) or Admin mid-delivery partner suspension | Escalates for mandatory fault attribution via `POST /operations/orders/{id}/attribute-undeliverable` (required before any `dispute-refund`). |
| Any non-terminal except `undeliverable` | `cancelled` | Support / Admin (`POST /operations/orders/{id}/force-cancel`) | Blocked (`409`) on `delivered`, `cancelled`, `rejected`, and `undeliverable`. Releases active rider, expires pending offers/payments, reconciles subscription; for paid ordinary orders, issues capped refund (`issue_refund=true`) or credits kitchen (`issue_refund=false`). |

---

## 2. Kitchen Onboarding Lifecycle (`KitchenApplicationStatus`)

| From State | Allowed Next States | Actor | Mandatory Checks |
| :--- | :--- | :--- | :--- |
| *(new)* | `draft` | Kitchen (`POST /kitchen/application`) | One kitchen per owner; locality active; kitchen coordinates within `locality.service_radius_km` of locality center. |
| `draft`, `correction_required` | `submitted` | Kitchen (`POST /kitchen/application/submit`) | Document uploads allowed only in `draft` / `correction_required` (`409` otherwise); all 4 mandatory `DocumentType` records attached (`identity_proof`, `address_proof`, `fssai_licence` with `valid_until`, `kitchen_photo`). |
| `submitted` | `under_review`, `correction_required`, `approved`, `rejected` | Admin (`POST /admin/kitchen-applications/{id}/decision`) | For `approved`: all 4 doc types must have `verification_status = verified` and `fssai_licence` must have valid non-expired `valid_until`; overwrites `kitchen.fssai_valid_until` from verified doc. |
| `under_review` | `correction_required`, `approved`, `rejected` | Admin (`POST /admin/kitchen-applications/{id}/decision`) | Same approval checks; sets `kitchen.is_active = True` only on `approved`. |

---

## 3. Subscription & Fulfilment Lifecycles

### `CustomerSubscription.status` (`SubscriptionStatus`)
- **`full_plan`:** `pending_payment` → `active` (verified UPI webhook) or `expired` (`expire_unpaid_subscription`).
- **`per_meal`:** Starts directly in `active`.
- **Runtime states:** `active` ↔ `paused` (pause stamps `paused_at`, freezes upcoming meals, and holds plan capacity up to `max_subscription_pause_days`; resume clears `paused_at` and extends elapsed paused meals forward onto future eligible days; pausing past `max_subscription_pause_days` auto-cancels with pro-rata refund via `expire_paused_subscriptions` or synchronously on overdue resume).
- **Terminal states:** `completed` (automatically set by `maybe_complete_subscription` when zero `scheduled`/`paused` fulfilments remain) or `cancelled` (customer cancel or pause-expiry auto-cancel with capped pro-rata refund for unserved meals).

### `SubscriptionFulfilment.status` (`FulfilmentStatus`)
- `scheduled` → `paused` (subscription paused) → `scheduled` (resumed / rescheduled forward if date elapsed).
- `scheduled` → `skipped` (customer `skip-next`; immediate capped prepaid refund).
- `scheduled` → `delivered` (linked materialized order marked `delivered`; posts `1/N` earned ledger credit).
- `scheduled` → `cancelled` (subscription expired/cancelled, or materialized order cancelled/rejected).
- `scheduled` → `missed` (past-dated undispatched meal swept by `resolve_missed_fulfilments`, manual-accept order timeout, or undeliverable attribution; auto-refunds capped prepaid value unless customer fault).

---

## 4. Background Workers, Timers & Outbox (`app/workers/tasks.py`)

| Task | Trigger | Purpose |
| :--- | :--- | :--- |
| `expire_unaccepted_order` | Deferred (`kitchen_accept_seconds`) + cron | Auto-rejects unaccepted orders; reconciles subscription meals without kitchen reliability penalty; cancels pre-pickup orders if reliability auto-suspends kitchen. |
| `expire_unpaid_order` | Deferred (`upi_payment_seconds`) + cron | Auto-cancels unpaid orders and marks `payment_status = expired`. |
| `expire_unpaid_subscription` | Deferred (`upi_payment_seconds`) + cron | Expires abandoned `pending_payment` full-plan subscriptions to release plan capacity. |
| `expire_unpaid_fulfilment` | Deferred (`upi_payment_seconds`) + cron | Expires abandoned per-meal UPI intents. |
| `expire_delivery_offer` | Deferred (`delivery_offer_seconds`) + cron | Expires timed-out rider offer and retries next eligible partner up to `max_delivery_offer_attempts` (enqueues next timer post-commit). |
| `process_refund` | Post-commit + outbox sweep | Processes `INITIATED` refunds, increments `attempt_count`, records `provider_refund_ref`, notifies customer. |
| `deliver_push_notification` | Post-commit + outbox sweep | Delivers `QUEUED` push notifications to active `UserDeviceToken` rows and tracks `sent`/`failed`. |
| `auto_dispatch_due_fulfilments` | 1-min cron | Materializes today's paid meals inside `[slot_time - lead_minutes, slot_time + 60m]` IST when kitchen is approved, active, open, FSSAI-valid, and operating. |
| `resolve_missed_fulfilments` | 1-min cron | Marks past-dated undispatched `SCHEDULED` meals `MISSED` and initiates capped prepaid refunds. |
| `expire_paused_subscriptions` | 1-min cron | Auto-cancels `PAUSED` subscriptions where `paused_at <= now - max_subscription_pause_days`, releasing plan capacity and queuing capped pro-rata refunds. |
| `sweep_overdue_timers` | Cron (`second=0`) | Safety net for all overdue timers, waiting dispatch, auto-dispatch, missed meals, stale paused subscriptions, and stuck outbox rows (`created_at <= now - 15s`, `attempt_count < 5`). |

---

## 5. Concurrency & Database Invariants

1. **Mandatory Row-Lock Order:** Always lock `CustomerSubscription` before `SubscriptionFulfilment` (`SELECT ... FOR UPDATE`).
2. **Kitchen Capacity Serialization:** `POST /orders` locks the target `Kitchen` row (`with_for_update(of=Kitchen)`) before counting non-rejected/non-cancelled orders for `service_date` (IST).
3. **Partial Unique Indexes (`delivery_assignments`):**
   - `uq_delivery_assignments_active_order`: unique `order_id` where `failed_at IS NULL`.
   - `uq_delivery_assignments_active_partner`: unique `partner_id` where `delivered_at IS NULL AND failed_at IS NULL`.
4. **Polymorphic XOR Constraints:** `ck_payment_exactly_one_target` and `ck_refund_exactly_one_target` guarantee exactly one of `(order_id, subscription_id, fulfilment_id)` is non-null.
5. **Post-Commit Enqueueing:** Never enqueue an `arq` job before `await db.commit()` (all delivery offer timers use `DeferredJob` + `enqueue_deferred_jobs`).