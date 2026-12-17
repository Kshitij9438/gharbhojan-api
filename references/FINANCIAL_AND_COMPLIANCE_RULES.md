# FINANCIAL_AND_COMPLIANCE_RULES.md — Verified Money, Ledger, COD & FSSAI Spec

> **Verified Against:** `app/domain/ledger.py`, `app/domain/subscriptions.py`, `app/domain/order_machine.py`, `app/domain/geo.py`, `app/api/v1/ledger.py`, `app/api/v1/admin.py`.

---

## 1. Currency & Rounding Standard

- **Currency:** INR (`₹`).
- **Precision:** Every monetary computation uses Python `Decimal` quantized with `Decimal("0.01")` and `ROUND_HALF_UP`. `float` is forbidden for money.
- **Snapshots:** Orders snapshot `unit_price`, `subtotal`, `delivery_fee`, `commission_rate_snapshot`, and `total_amount` at creation. Subscriptions snapshot `plan_title_snapshot`, `is_veg_snapshot`, `price_snapshot`, and `per_meal_price_snapshot` at purchase. Subsequent menu or config edits never mutate historical records.

---

## 2. Earned-on-Delivery Kitchen Ledger Rules

| Event | Ledger Entry Type | Gross | Commission | Net | Idempotency Key Pattern |
| :--- | :--- | :--- | :--- | :--- | :--- |
| One-time order `delivered` | `order_payout` | `order.subtotal` | `subtotal * commission_rate_snapshot` | `gross - commission` | `order_delivery:{order.id}` |
| Subscription meal `delivered` (`full_plan` or `per_meal`) | `customer_meal_subscription` | `sub.price_snapshot / N` (full_plan) or `order.subtotal` (per_meal) | `gross * commission_rate_snapshot` | `gross - commission` | `fulfilment_earned:{fulfilment.id}` |
| Full-plan subscription UPI verified | *(none)* | — | — | `0.00` | No upfront unearned credit (`ADR-003`). |
| Support dispute refund (`debit_kitchen=true`) | `adjustment` | `0.00` | `0.00` | Negative reversal capped to earned net | `refund_reversal:{refund.id}` |
| Admin manual adjustment (`FR-087`) | `adjustment` | `0.00` | `0.00` | `+/- body.amount` (non-zero) | Audited manual entry |
| Admin kitchen platform fee (`FR-086`, `FR-089`) | `kitchen_platform_fee` | `body.amount` | `0.00` | `-body.amount` (`payout_status=pending`) | Audited fee charge (separate from meal plans) |

### Payout Settlement (`POST /api/v1/ledger/admin/settle-payout`)
1. Locks all `KitchenLedgerEntry` rows for `kitchen_id` with `payout_status = pending` (`FOR UPDATE`).
2. Sums `net_amount` (combining earned order/subscription credits, adjustments, and negative platform-fee entries).
3. Rejects (`409`) if no pending entries exist or if net pending balance `<= 0`.
4. Creates `KitchenPayout` with unique `provider_reference` (`409` on duplicate), links `entry.payout_id`, marks fee entries `deducted` and credit/adjustment entries `settled`, and records an audit log.

---

## 3. Refund Rules & Capping

- **Cumulative Refund Cap:** `remaining_refundable_amount(db, payment)` subtracts all existing non-failed refunds linked to `payment.id` from `payment.amount` so cumulative partial refunds (skips + misses + dispute refunds + cancellation) can never exceed the original captured payment.
- **Subscription Cancellation (`full_plan`):** Refunds `price_snapshot * (unserved_cancellable_meals / total_meals)` capped at `remaining_refundable_amount`. Because kitchens are credited only on delivery, cancellation never causes a negative kitchen clawback.
- **Subscription Skip (`skip-next`):** Immediately initiates a `1/N` refund (`full_plan`) or paid meal refund (`per_meal`) on skip.
- **Undeliverable Fault Attribution (`FR-096`, `BR-027`, `BR-028`):**
  - `kitchen`, `delivery_partner`, or `platform` fault → initiates full order or meal refund for paid UPI.
  - `customer` fault → no automatic refund; if COD, increments `customer.cod_failed_count` and applies `cod_suspension_days` suspension once `cod_max_failed_before_suspend` is reached.
  - Support/Admin may still issue an audited exception refund post-delivery or post-attribution via `POST /api/v1/operations/orders/{id}/dispute-refund`.

---

## 4. COD Eligibility & Configurable Platform Guardrails (`PlatformConfig`)

Default values seeded by `get_or_create_platform_config()` and editable via audited `PATCH /api/v1/admin/config`:

| Setting | Default | Bounds | Purpose |
| :--- | :--- | :--- | :--- |
| `commission_rate` | `0.1200` (12%) | `0.0000`–`0.5000` | Snapshotted platform commission on order/meal gross |
| `kitchen_accept_seconds` | `120` | `30`–`600` | Kitchen acceptance SLA (`NFR-004`) |
| `upi_payment_seconds` | `300` | `60`–`1800` | Customer UPI/COD checkout window (`OQ-002`) |
| `max_cod_amount` | `500.00` | `0.00`–`50000.00` | Max order/meal amount eligible for COD |
| `cod_require_prepaid_first_order` | `true` | bool | Requires at least 1 delivered order before COD |
| `cod_max_failed_before_suspend` | `2` | `1`–`20` | Customer-fault COD failures before temporary COD block |
| `cod_suspension_days` | `14` | `1`–`365` | Duration of COD suspension |
| `delivery_offer_seconds` | `60` | `15`–`300` | Rider offer acceptance window (`OQ-010`) |
| `delivery_base_payout` / `delivery_per_km_payout` | Configurable | `>= 0` | Rider offer payout calculation |
| `max_delivery_offer_attempts` | `3` | `1`–`10` | Max offer retries before admin escalation alert |
| `kitchen_incident_warn_limit` / `suspend_limit` | `1` / `3` | `suspend > warn` | Rolling-window reliability escalation (`OQ-020`) |
| `incident_window_days` | `30` | `1`–`365` | Lookback window for kitchen reliability incidents |
| `subscription_auto_confirm` | `true` | bool | Auto-confirm vs manual-accept subscription dispatch (`OQ-004`) |
| `subscription_dispatch_lead_minutes` | `60` | `15`–`240` | IST lead window before default slot serving time |

---

## 5. FSSAI Compliance Enforcement (`NFR-018`)

1. **No Owner Self-Assertion:** `KitchenCreateRequest` does not accept `fssai_valid_until`; owners must upload an `fssai_licence` document containing `valid_until`.
2. **Authoritative Approval Overwrite:** On `POST /api/v1/admin/kitchen-applications/{id}/decision` (`approved`), the API verifies all 4 required documents are `verified`, checks the verified `fssai_licence` has a valid non-expired IST date, and unconditionally sets `kitchen.fssai_valid_until` from the verified document.
3. **Runtime Fail-Closed Gates:** Any kitchen where `is_fssai_valid(kitchen.fssai_valid_until)` is `False` (missing or `< ist_today()`) is automatically blocked from:
   - Customer discovery (`GET /customer/kitchens`) and public plan listings (`GET /subscriptions/plans`)
   - New orders (`POST /orders`, `POST /orders/quote`) and accepting pending orders (`POST /orders/{id}/kitchen/accept`)
   - Publishing plans (`POST /subscriptions/plans`), new subscriptions (`POST /subscriptions`), resuming paused subscriptions, manual dispatch, and cron auto-dispatch
   - Admin kitchen reinstatement (`POST /admin/kitchens/{id}/suspend?is_active=true`)
4. **Audited Compliance Review:** Admins monitor missing, expired, or soon-expiring kitchens via `GET /api/v1/admin/kitchens/compliance-review` and record verified renewals via `PATCH /api/v1/admin/kitchens/{id}/fssai`.