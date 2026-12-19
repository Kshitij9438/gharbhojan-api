# API_CONTRACT_SUMMARY.md — Verified `/api/v1` Endpoints, RBAC & Security Contracts

> **Mount Prefix:** All versioned routes mount under `/api/v1` in `app/main.py` (`GET /health` sits at root).  
> **Auth Header:** `Authorization: Bearer <HS256 JWT>` (re-verifies `User.status == ACTIVE` on every request).  
> **Verified Against:** `v0.3.0` — Alembic head `c9d0e1f2a3b4` (Post-Track 4 / `ADR-013`).

---

## 1. Endpoint & Role-Access Matrix

| Prefix | Endpoint | Allowed Roles | Key Contract Notes |
| :--- | :--- | :--- | :--- |
| `/` | `GET /health` | Public | Returns `{"status": "ok", "postgres": true, "redis": true}` or `503`. |
| `/auth` | `POST /register`, `POST /login` | Public | Rate-limited (`auth` bucket, default `20/min` per IP). Self-register restricted to `customer` and `kitchen` (`403` for staff/delivery; `409` on duplicate phone or email); login rejects non-active accounts (`403`). Both return `access_token` + rotating `refresh_token`. |
| `/auth` | `POST /otp/request`, `POST /otp/verify` | Public | Rate-limited (`auth` bucket). `otp/request` enforces `OTP_COOLDOWN_SECONDS` (`429` + `Retry-After`), sends 6-digit OTP via `SmsProvider` (`dev`/`msg91`), stores only `HMAC-SHA256` digest. `otp/verify` locks challenge `FOR UPDATE` (5-min TTL, max 5 attempts, single-use), stamps `phone_verified_at`, auto-registers `customer`/`kitchen` on `purpose=register` (`403` for staff roles, `422` if `full_name` missing), and returns `access_token` + `refresh_token`. |
| `/auth` | `POST /refresh`, `POST /logout` | Public (`/refresh`), Any authenticated (`/logout`) | `/refresh` is rate-limited (`auth` bucket), rotates `refresh_token` under `FOR UPDATE`, and revokes **all** user sessions on rotated-token replay (`401`). `/logout` (`204`) revokes the caller's refresh token. |
| `/auth` | `GET /me`, `PATCH /me` | Any authenticated | `UserOut` includes `phone_verified_at`; `PATCH /me` rejects explicit `null` on non-nullable fields (`422`). |
| `/auth` | `POST`/`GET`/`PATCH`/`DELETE /addresses` | `customer` | Full customer address CRUD scoped to `user.id`. |
| `/customer` | `GET /kitchens`, `GET /kitchens/{kitchen_id}/menu` | Public / `customer` | Offline Haversine radius filter, FSSAI filter, IST combined `daily_capacity` hiding (active orders + undispatched subscription meals, `FR-017`), penalty demotion. |
| `/kitchen` | `POST /application`, `POST /application/documents`, `POST /application/submit` | `kitchen` | Checks coordinates inside locality radius; requires `valid_until` on `fssai_licence`; document upload restricted to `draft` / `correction_required` (`409` otherwise). |
| `/kitchen` | `GET /me`, `PATCH /profile`, `PATCH /ops` | `kitchen` | `PATCH /ops` requires approved & active kitchen; fail-closed hours/days and taxonomy/clock `meal_slots` validation (`422`). |
| `/kitchen` | `POST /menu`, `PATCH /menu/{id}`, `PATCH /menu/{id}/availability`, `DELETE /menu/{id}` | `kitchen` | Validates `meal_slots` (`422`); soft-deactivates (`is_active=false`) to preserve order snapshots; rejects `null` on required fields. |
| `/uploads` | `POST /presign` | `kitchen` / `customer` (purpose-scoped) | `201 Created`; validates role, MIME allowlist, and size ceiling (10 MB for `verification_document`; 5 MB for `kitchen_cover`, `menu_item_photo`, `review_photo`); returns server-owned `file_key`, signed `upload_url`, `headers`, `expires_in`, and `public_url` (`null` for `private/` keys). |
| `/orders` | `POST /quote`, `POST ""`, `POST /{id}/cancel`, `POST /{id}/payment/select` | `customer` | `POST /quote` enforces combined `daily_capacity` (`FR-017`) and returns routed `distance_km`, `estimated_travel_mins`, `routing_provider`, and COD eligibility (`2s` fallback to Haversine). `POST ""` is rate-limited (`orders` bucket, default `30/min` per user), supports optional `Idempotency-Key` header, computes route before locking `Kitchen`, enforces combined `daily_capacity`, and creates `waiting_acceptance`. `payment/select` returns `provider_reference` and `checkout_payload` for UPI (`502` if payment gateway fails). |
| `/orders` | `GET ""`, `GET /{id}`, `GET /{id}/refunds` | Role-scoped | `INT-004` redaction applied; `support` reads write `audit_logs`. |
| `/orders` | `GET /{id}/tracking` | `customer` (owner), `delivery` (assigned), `support`, `admin` | `FR-063`: Returns live `rider_lat`, `rider_lng`, `distance_remaining_km`, `eta_mins`, `routing_provider`, and `updated_at` strictly while `order.status` is `partner_assigned` (to kitchen) or `picked_up` (to customer). Returns `tracking_active: false` with `null` coordinates outside active delivery; `403` for `kitchen`. |
| `/orders` | `POST /{id}/kitchen/{accept,reject,prepare,delay,ready,cancel}` | `kitchen` | `accept`, `prepare`, and `ready` reject inactive/suspended or FSSAI-expired kitchens (`403`); `cancel` creates capped refunds and triggers auto-cancel of other pre-pickup orders if reliability auto-suspends kitchen. |
| `/webhooks` | `POST /upi` | Gateway (HMAC) | Rate-limited (`webhooks` bucket, default `120/min` per IP). Accepts `X-Webhook-Signature` (`dev`) or `X-Razorpay-Signature` (`razorpay`); provider-verified, idempotent, and amount-checked. |
| `/delivery` | `GET /me`, `GET /active`, `PATCH /availability`, `POST /location` | `delivery` | Going online triggers post-commit waiting-order dispatch; `POST /location` updates `current_lat`/`current_lng` for live tracking (`FR-063`) without toggling `is_online`. |
| `/delivery` | `GET /offers`, `POST /offers/{id}/{accept,reject}` | `delivery` | `accept` enforces single active delivery via DB partial unique index (`409` on conflict). |
| `/delivery` | `POST /orders/{id}/{pickup,complete,undeliverable}` | `delivery` | `complete` posts idempotent earned ledger credit; `undeliverable` escalates to operations. |
| `/subscriptions` | `POST /plans`, `PATCH /plans/{id}`, `DELETE /plans/{id}`, `GET /kitchen/fulfilments`, `POST /fulfilments/{id}/dispatch` | `kitchen` | Plans validate `slots` against taxonomy/clock and kitchen `meal_slots` & `operating_days`; `PATCH /plans/{id}` rejects explicit `null` on non-nullable fields (`422`); `DELETE /plans/{id}` (`204`) soft-deactivates without affecting existing subscribers (`FR-052`); manual dispatch requires `kitchen.is_open` (`409` if closed) and today IST. |
| `/subscriptions` | `GET /plans` | Public | Filters out inactive plans and inactive or FSSAI-expired kitchens. |
| `/subscriptions` | `POST ""`, `GET /mine`, `POST /{id}/payment/retry`, `POST /{id}/fulfilments/{fid}/pay`, `GET /{id}/refunds`, `POST /{id}/{pause-toggle,skip-next,cancel}` | `customer` | `POST ""` is rate-limited (`orders` bucket) and supports optional `Idempotency-Key` header. Capacity counts `active` + `pending_payment` + `paused`; UPI checkout/retry/per-meal pay return `checkout_payload` (`502` on gateway outage); pause requires ≥1 undispatched upcoming meal (`409`), stamps `paused_at`, and auto-cancels/refunds if resumed past `max_subscription_pause_days` (`409`); skip refunds immediately (capped); resume extends elapsed paused days. |
| `/ledger` | `GET /kitchen/me` | `kitchen` | Returns positive `completed_order_count`, gross sales, commission, adjustments, isolated `refund_reversal:` reversals, platform fees, pending & settled totals. |
| `/ledger` | `POST /admin/{platform-fee,adjustment,settle-payout}` | `admin` | All actions audited; settlement requires positive net pending balance (`409` on duplicate `provider_reference`). |
| `/operations` | `POST /orders/{id}/{attribute-undeliverable,dispute-refund,force-cancel}`, `GET /kitchens/{id}/incidents` | `support`, `admin` | `attribute-undeliverable` credits kitchen on `customer` fault and refunds on non-customer fault; `dispute-refund` requires prior `UndeliverableResolution` for `undeliverable` orders (`409`) and enforces per-order/per-meal caps; `force-cancel` returns `409` on `undeliverable` and credits kitchen on paid ordinary orders when `issue_refund=false`. |
| `/operations` | `POST /orders/{id}/manual-assign-partner` | `admin` | Requires active, online, idle delivery partner and order in `ready_for_pickup`. |
| `/admin` | `GET /dashboard`, `GET`/`PATCH /config`, `POST`/`PATCH`/`GET /localities` | `admin` (read subset: `support`/`kitchen`/`customer`) | `PATCH /config` supports `max_subscription_pause_days` (`1..180`) and enforces `kitchen_incident_suspend_limit > kitchen_incident_warn_limit`; duplicate `(city, name)` locality returns `409`. |
| `/admin` | `POST`/`GET /users`, `PATCH /users/{id}/status` | `admin` | Provisioning restricted to `delivery`/`support`/`admin` (`409` on duplicate phone/email); suspension revokes all active refresh tokens (audited) and cascades to kitchen (auto-cancelling pre-pickup orders) or active rider runs. |
| `/admin` | `GET /kitchen-applications`, `GET /kitchen-applications/{id}/documents`, `POST /documents/{id}/review`, `POST /kitchen-applications/{id}/decision`, `GET /kitchens/compliance-review`, `PATCH /kitchens/{id}/fssai`, `POST /kitchens/{id}/suspend`, `GET /audit-logs` | `admin` | Queue redacts `file_key` & `document_number`; `/documents` audits every view and attaches short-lived signed `download_url`; `decision=approved` overwrites `fssai_valid_until`; `suspend?is_active=false` auto-cancels/refunds pre-pickup orders and returns `cancelled_order_ids` & `active_delivery_order_ids`. |
| `/reviews`, `/support` | Customer reviews, support tickets, public/internal notes, case search | Role-scoped | Reviews require `delivered` order (no kitchen replies); internal notes visible to `support`/`admin` only. |
| `/notifications` | Device token CRUD, inbox list, mark-read, mark-all-read | Any authenticated | Transactional alerts bypass non-transactional opt-out preferences; upcoming meal reminders (`entity_type="subscription_reminder"`) honor `subscription_reminders` opt-out; permanently rejected Expo tokens (`DeviceNotRegistered`) are auto-deactivated (`is_active=false`). |

---

## 2. Perimeter Headers, Idempotency & Rate Limiting (`ADR-011`)

### Request Tracing & Baseline Security Headers
- Every response echoes a sanitized `X-Request-ID` (`^[A-Za-z0-9._-]{1,64}$`, or a freshly minted 32-char UUID4 hex if absent/invalid).
- Every response includes `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, and `Referrer-Policy: no-referrer`.
- OpenAPI docs (`/docs`, `/redoc`, `/openapi.json`) return `404` when `APP_ENV=production` (unless overridden via `ENABLE_DOCS=true`).

### Idempotency Contract (`POST /api/v1/orders`, `POST /api/v1/subscriptions`)
- **Header:** Optional `Idempotency-Key` (`^[A-Za-z0-9._:-]{1,128}$`; invalid format → `422`).
- **Scope:** `(user_id, endpoint, key)` stored in Postgres `idempotency_keys` with `IDEMPOTENCY_TTL_HOURS` (default `24h`).
- **Replay:** Same key + identical canonical JSON SHA-256 fingerprint → returns stored `201` body with `X-Idempotency-Replayed: true` and zero duplicate DB writes or `arq` jobs.
- **Conflict:** Same key + different payload, or concurrent in-progress request → `409 Conflict`.

### Sliding-Window Rate Limiting (`Redis ZSET`)
- **Buckets:** `auth` (`POST /auth/login`, `/auth/register`, `/auth/otp/request`, `/auth/otp/verify`, `/auth/refresh`, per IP), `orders` (`POST /orders`, `/subscriptions`, per JWT `sub` or IP), `webhooks` (`POST /webhooks/upi`, per IP).
- **Headers:** `X-RateLimit-Limit` and `X-RateLimit-Remaining` on matched routes; `429 Too Many Requests` (`{"code": "RATE_LIMIT_EXCEEDED", ...}`) with `Retry-After` when exceeded.
- **Resilience:** Fails open with a warning log on transient Redis errors.

---

## 3. Privacy Redaction & Storage Isolation Contracts

### Doorstep Address Redaction (`INT-004`)

- **Full `delivery_address_snapshot` (`label`, `line1`, `landmark`, `area`, `city`, `pincode`, `lat`, `lng`) is returned ONLY to:**
  - The owning `customer`
  - `admin` and `support` (with audit log for `support`)
  - The assigned `delivery` partner **strictly while** `order.status` is `partner_assigned` or `picked_up`
- **Redacted `{area, city, pincode}` ONLY is returned to:**
  - `kitchen` (on all order and subscription fulfilment endpoints)
  - `delivery` partner when viewing pending/retried offers **and** after delivery completes (`delivered`, `undeliverable`, `cancelled`)

### Live Rider Location Isolation (`FR-063`)

- `GET /api/v1/orders/{order_id}/tracking` exposes `rider_lat`, `rider_lng`, and routed `eta_mins` **strictly while** `order.status` is `partner_assigned` or `picked_up`.
- Once delivered, cancelled, or undeliverable, the endpoint returns `tracking_active: false` with `null` coordinates. `kitchen` accounts are always denied (`403`).

### Verification Document Redaction & Presigned Access (`FR-012`)

- `POST /api/v1/uploads/presign` forces verification documents under `private/verification/{user_id}/{uuid}.{ext}` (`public_url = null`), isolating KYC/FSSAI scans from public photo prefixes (`public/kitchens/...`, `public/reviews/...`).
- `GET /api/v1/admin/kitchen-applications` returns `VerificationDocSummaryOut` (omits `file_key`, `document_number`, and `download_url`).
- `GET /api/v1/admin/kitchen-applications/{application_id}/documents` is the sole admin endpoint returning `VerificationDocOut` (with short-lived signed `download_url`) and writes `audit_logs(action="verification_documents.viewed")` on every access.

---

## 4. UPI Webhook Security Contract (`POST /api/v1/webhooks/upi`)

1. **Signature Verification & Parsing (`PaymentProvider.verify_and_parse_webhook`):**
   - Reads `X-Webhook-Signature` or `X-Razorpay-Signature` (missing → `401`).
   - **`PAYMENT_PROVIDER=dev`:** Verifies `HMAC-SHA256(UPI_WEBHOOK_SECRET, raw_body)` via `hmac.compare_digest` (stripping optional `sha256=` prefix) and parses `UpiWebhookPayload` (`provider_reference`, `status` in `{"succeeded", "failed"}`, `amount: Decimal`).
   - **`PAYMENT_PROVIDER=razorpay`:** Verifies `HMAC-SHA256(RAZORPAY_WEBHOOK_SECRET, raw_body)` via `hmac.compare_digest` and parses `payment.captured` / `order.paid` (`succeeded`) or `payment.failed` (`failed`), extracting `payload.payment.entity.order_id` as `provider_reference` and converting integer paise `amount` to `Decimal` INR.
   - Invalid signature → `401`; malformed or unsupported event → `422`.
2. **Reference Lookup & Row Lock:** Lock `Payment` row by `provider_reference` with `FOR UPDATE`. Unknown ref → `404`.
3. **Idempotency:** Already `paid` (or already `failed` on a `failed` callback) → `200 {"status": "already_processed"}`.
4. **Amount Integrity:** Quantize both expected and received amounts to `0.01` (`ROUND_HALF_UP`). Mismatch → records `audit_logs(action="payment.amount_mismatch")` and returns `422`.
5. **Late / Conflicting Payment Protection:** If a `succeeded` callback arrives after window expiry or after the order/subscription/fulfilment left its payable state, record payment `paid`, auto-create an idempotent `Refund`, commit, and enqueue `process_refund`.