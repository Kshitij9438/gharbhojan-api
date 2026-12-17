# DOMAIN_STATE_MACHINES.md — Verified Lifecycles, Timers & Concurrency

> **Verified Against:** `app/models/`, `app/domain/`, `app/api/v1/`, `app/workers/tasks.py` (Alembic head `f6a7b8c9d0e1`).

---

## 1. Order Lifecycle (`OrderStatus`)

### Valid Transitions

| From State | To State | Actor / Trigger | Guard & Side Effects |
| :--- | :--- | :--- | :--- |
| *(new)* | `waiting_acceptance` | Customer (`POST /orders`) or Subscription dispatch (`subscription_auto_confirm=false`) | Locks `Kitchen` row; enforces approved/active, FSSAI valid, operating days/hours/slots, radius, IST `service_date` daily capacity; sets `acceptance_deadline_at`; enqueues `expire_unaccepted_order`. |
| *(new)* | `payment_confirmed` | Subscription dispatch (`subscription_auto_confirm=true`) | Materializes paid (`full_plan` or paid/COD `per_meal`) fulfilment directly into `payment_confirmed`. |
| `waiting_acceptance` | `cancelled` | Customer (`POST /orders/{id}/cancel`) | Allowed only before acceptance deadline; reconciles linked subscription fulfilment & refunds if applicable. |
| `waiting_acceptance` | `rejected` | Kitchen (`POST /orders/{id}/kitchen/reject`) or Worker (`expire_unaccepted_order`) | Reconciles linked subscription fulfilment & refunds. On timeout, logs `KitchenIncident(ACCEPTANCE_TIMEOUT)` for non-subscription orders only. |
| `waiting_acceptance` | `payment_pending` | Kitchen (`POST /orders/{id}/kitchen/accept`) | One-time orders only; requires active approved kitchen + valid FSSAI; sets `payment_deadline_at`; enqueues `expire_unpaid_order`. |
| `waiting_acceptance` | `payment_confirmed` | Kitchen (`POST /orders/{id}/kitchen/accept`) | Pre-paid subscription orders (manual-accept mode); skips second payment window (`payment_deadline_at = None`). |
| `payment_pending` | `payment_confirmed` | Customer (`POST /orders/{id}/payment/select` with `cod`) or Webhook (`POST /webhooks/upi` `succeeded`) | Verifies payment window open, COD eligibility or HMAC + exact amount. |
| `payment_pending` | `cancelled` | Worker (`expire_unpaid_order`) or Late Webhook / Select check | Marks `payment_status = expired`; late UPI webhook auto-queues full refund. |
| `payment_pending` / `payment_confirmed` / `preparing` | `cancelled` | Kitchen (`POST /orders/{id}/kitchen/cancel`) | Logs `KitchenIncident(POST_ACCEPTANCE_CANCEL)`; reconciles subscription or initiates full refund if UPI paid. |
| `payment_confirmed` | `preparing` | Kitchen (`POST /orders/{id}/kitchen/prepare`) | Hard-gated (`FR-094`): impossible before payment confirmed or COD selected. |
| `preparing` | `ready_for_pickup` | Kitchen (`POST /orders/{id}/kitchen/ready`) | Dispatches nearest eligible online idle partner via `dispatch_next_delivery_offer`. |
| `ready_for_pickup` | `partner_assigned` | Delivery (`POST /delivery/offers/{id}/accept`) or Admin (`POST /operations/orders/{id}/manual-assign-partner`) | Creates active `DeliveryAssignment`; guarded by partial unique indexes on active order and active partner. |
| `partner_assigned` | `ready_for_pickup` | Admin (`PATCH /admin/users/{id}/status` suspending partner pre-pickup) | Marks assignment `failed_at` (preserving history) and re-queues dispatch. |
| `partner_assigned` | `picked_up` | Delivery (`POST /delivery/orders/{id}/pickup`) | Stamps `assignment.picked_up_at`. |
| `picked_up` | `delivered` | Delivery (`POST /delivery/orders/{id}/complete`) | Marks COD collected if applicable; posts idempotent earned ledger credit; marks linked fulfilment `delivered` and checks subscription completion; dispatches waiting orders if partner remains online. |
| `partner_assigned` / `picked_up` | `undeliverable` | Delivery (`POST /delivery/orders/{id}/undeliverable`) or Admin mid-delivery partner suspension | Escalates for mandatory fault attribution via `POST /operations/orders/{id}/attribute-undeliverable`. |
| Any non-terminal except `undeliverable` | `cancelled` | Support / Admin (`POST /operations/orders/{id}/force-cancel`) | Blocked (`409`) on `delivered`, `cancelled`, `rejected`, and `undeliverable`. Releases active rider, expires pending offers/payments, reconciles subscription, optional refund. |

---

## 2. Kitchen Onboarding Lifecycle (`KitchenApplicationStatus`)

| From State | Allowed Next States | Actor | Mandatory Checks |
| :--- | :--- | :--- | :--- |
| *(new)* | `draft` | Kitchen (`POST /kitchen/application`) | One kitchen per owner; locality active; kitchen coordinates within `locality.service_radius_km` of locality center. |
| `draft`, `correction_required` | `submitted` | Kitchen (`POST /kitchen/application/submit`) | All 4 mandatory `DocumentType` records attached (`identity_proof`, `address_proof`, `fssai_licence` with `valid_until`, `kitchen_photo`). |
| `submitted` | `under_review`, `correction_required`, `approved`, `rejected` | Admin (`POST /admin/kitchen-applications/{id}/decision`) | For `approved`: all 4 doc types must have `verification_status = verified` and `fssai_licence` must have valid non-expired `valid_until`; overwrites `kitchen.fssai_valid_until` from verified doc. |
| `under_review` | `correction_required`, `approved`, `rejected` | Admin (`POST /admin/kitchen-applications/{id}/decision`) | Same approval checks; sets `kitchen.is_active = True` only on `approved`. |

---

## 3. Subscription & Fulfilment Lifecycles

### `CustomerSubscription.status` (`SubscriptionStatus`)
- **`full_plan`:** `pending_payment` → `active` (verified UPI webhook) or `expired` (`expire_unpaid_subscription`).
- **`per_meal`:** Starts directly in `active`.
- **Runtime states:** `active` ↔ `paused` (pause freezes upcoming meals and holds plan capacity; resume extends elapsed paused meals forward onto future eligible days).
- **Terminal states:** `completed` (automatically set by `maybe_complete_subscription` when zero `scheduled`/`paused` fulfilments remain) or `cancelled` (customer cancel with pro-rata refund for unserved meals).

### `SubscriptionFulfilment.status` (`FulfilmentStatus`)
- `scheduled` → `paused` (subscription paused) → `scheduled` (resumed / rescheduled forward if date elapsed).
- `scheduled` → `skipped` (customer `skip-next`; immediate prepaid refund).
- `scheduled` → `delivered` (linked materialized order marked `delivered`; posts `1/N` earned ledger credit).
- `scheduled` → `cancelled` (subscription expired/cancelled, or materialized order cancelled/rejected).
- `scheduled` → `missed` (past-dated undispatched meal swept by `resolve_missed_fulfilments`, manual-accept order timeout, or undeliverable attribution; auto-refunds prepaid value unless customer fault).

---

## 4. Background Workers, Timers & Outbox (`app/workers/tasks.py`)

| Task | Trigger | Purpose |
| :--- | :--- | :--- |
| `expire_unaccepted_order` | Deferred (`kitchen_accept_seconds`) + cron | Auto-rejects unaccepted orders; reconciles subscription meals without kitchen reliability penalty. |
| `expire_unpaid_order` | Deferred (`upi_payment_seconds`) + cron | Auto-cancels unpaid orders and marks `payment_status = expired`. |
| `expire_unpaid_subscription` | Deferred (`upi_payment_seconds`) + cron | Expires abandoned `pending_payment` full-plan subscriptions to release plan capacity. |
| `expire_unpaid_fulfilment` | Deferred (`upi_payment_seconds`) + cron | Expires abandoned per-meal UPI intents. |
| `expire_delivery_offer` | Deferred (`delivery_offer_seconds`) + cron | Expires timed-out rider offer and retries next eligible partner up to `max_delivery_offer_attempts`. |
| `process_refund` | Post-commit + outbox sweep | Processes `INITIATED` refunds, increments `attempt_count`, records `provider_refund_ref`, notifies customer. |
| `deliver_push_notification` | Post-commit + outbox sweep | Delivers `QUEUED` push notifications to active `UserDeviceToken` rows and tracks `sent`/`failed`. |
| `auto_dispatch_due_fulfilments` | 1-min cron | Materializes today's paid meals inside `[slot_time - lead_minutes, slot_time + 60m]` IST when kitchen is approved, active, open, FSSAI-valid, and operating. |
| `resolve_missed_fulfilments` | 1-min cron | Marks past-dated undispatched `SCHEDULED` meals `MISSED` and initiates capped prepaid refunds. |
| `sweep_overdue_timers` | Cron (`second=0`) | Safety net for all overdue timers, waiting dispatch, auto-dispatch, missed meals, and stuck outbox rows (`created_at <= now - 15s`, `attempt_count < 5`). |

---

## 5. Concurrency & Database Invariants

1. **Mandatory Row-Lock Order:** Always lock `CustomerSubscription` before `SubscriptionFulfilment` (`SELECT ... FOR UPDATE`).
2. **Kitchen Capacity Serialization:** `POST /orders` locks the target `Kitchen` row (`with_for_update(of=Kitchen)`) before counting non-rejected/non-cancelled orders for `service_date` (IST).
3. **Partial Unique Indexes (`delivery_assignments`):**
   - `uq_delivery_assignments_active_order`: unique `order_id` where `failed_at IS NULL`.
   - `uq_delivery_assignments_active_partner`: unique `partner_id` where `delivered_at IS NULL AND failed_at IS NULL`.
4. **Polymorphic XOR Constraints:** `ck_payment_exactly_one_target` and `ck_refund_exactly_one_target` guarantee exactly one of `(order_id, subscription_id, fulfilment_id)` is non-null.
5. **Post-Commit Enqueueing:** Never enqueue an `arq` job before `await db.commit()`.