# STANDARDS_AND_GATES.md — Engineering Standards & Automated Quality Gates

> **Scope:** Mandatory design principles, security controls, accessibility contract rules, and automated verification gates for `gharbhojan-api` (and its paired Admin/Support web portals).  
> **Rule:** No PR merges to `main` and no release deploys to staging/production with a failing blocking gate.

---

## 1. Design Standards — SOLID Applied to `gharbhojan-api`

We apply SOLID pragmatically inside our modular async monolith—no ceremonial wrapper layers, no over-abstraction.

| Principle | Practical Rule in This Codebase | Concrete Example |
| :--- | :--- | :--- |
| **S — Single Responsibility** | Separate HTTP transport (`app/api/v1/`), domain state & money math (`app/domain/`), persistence/constraints (`app/models/`), and I/O contracts (`app/schemas/`). | `orders.py` validates HTTP/RBAC and commits; `order_machine.py` enforces state transitions; `ledger.py` posts idempotent earnings. |
| **O — Open/Closed** | Add new operational policies via `PlatformConfig` columns or new provider adapters rather than branching core workflows with hardcoded constants. | Adding a live UPI gateway (Razorpay/Cashfree) implements a `PaymentProvider` protocol instead of rewriting `orders.py` or `webhooks.py`. |
| **L — Liskov Substitution** | Dev stubs and live provider adapters must satisfy identical return types, idempotency guarantees, and failure semantics. | `DevPaymentProvider` and `RazorpayPaymentProvider` both return typed intent/refund results and raise the same domain provider error on transient failure. |
| **I — Interface Segregation** | Keep schemas and provider protocols narrow and role-specific; never reuse a single fat schema across Customer, Kitchen, Delivery, and Admin. | `VerificationDocSummaryOut` (queue view) vs `VerificationDocOut` (audited document view); `KitchenPublicOut` vs `KitchenOwnerProfileOut`. |
| **D — Dependency Inversion** | High-level routers and `arq` workers depend on FastAPI `Depends(...)`, `app/domain/` helpers, and thin `Protocol` interfaces—not directly on external SDKs. | `get_db`, `require_roles(...)`, and `app.state.arq` are injectable and cleanly overridden in `tests/conftest.py`. |

---

## 2. Security Standards — OWASP API Security Top 10

Every endpoint, webhook, and worker task is evaluated against the OWASP API Security Top 10 and SRS security/privacy requirements (`NFR-006`, `NFR-007`, `NFR-008`, `NFR-017`, `FR-012`, `INT-004`).

| OWASP Risk | Enforced Controls (Current) | Required Pre-Launch Gate |
| :--- | :--- | :--- |
| **API1: Broken Object Level Authorization (BOLA)** | Every customer, kitchen, delivery, and ticket route scopes queries by `user.id`, `kitchen.owner_id`, or active `DeliveryAssignment.partner_id`. | Every new resource endpoint must include an automated cross-user `403`/`404` negative test. |
| **API2: Broken Authentication** | Argon2 (`pwdlib[argon2]`) password hashing; HS256 JWT with `sub`/`role`/`iat`/`exp`; `get_current_user` re-checks `User.status == ACTIVE` on every request; `JWT_SECRET >= 32` chars enforced at startup. | Add phone OTP verification (`OQ-013`), short-lived access tokens + revocable refresh tokens, and login brute-force lockouts. |
| **API3: Broken Object Property Level Authorization** | Strict Pydantic v2 schemas; explicit `None` rejection on non-nullable `PATCH` fields; `INT-004` doorstep address redaction for kitchens and non-active riders; `FR-012` redaction of `file_key` & `document_number` in admin queue views; owner cannot supply `fssai_valid_until`. | Add response-model tests asserting zero leakage of `password_hash`, `file_key`, or doorstep GPS on every new endpoint. |
| **API4: Unrestricted Resource Consumption** | Bounded pagination (`limit <= 100` / `200`), item quantity caps (`1..20`), `MAX_OUTBOX_ATTEMPTS = 5`, DB pool pre-ping. | Add Redis sliding-window rate limiting on `/auth/login`, `/auth/register`, `/orders`, `/orders/quote`, and `/webhooks/upi`; enforce upload size limits when R2/S3 lands. |
| **API5: Broken Function Level Authorization** | Mandatory `Depends(require_roles(...))` on every privileged route; self-registration restricted to `customer` and `kitchen`; admins cannot self-suspend. | Keep an endpoint-vs-role matrix test verifying unauthorized roles always receive `403`. |
| **API6: Unrestricted Access to Sensitive Business Flows** | Server-authoritative 2-min accept and 5-min UPI timers (`NFR-004`); hard payment gate before prep (`FR-094`); COD limits/prepaid-first-order/suspension (`FR-095`); earned-on-delivery ledger + unique `idempotency_key`; partial unique index blocking rider double-accept. | Add `Idempotency-Key` header support on `POST /orders` and `POST /subscriptions` to block duplicate submissions on flaky mobile networks. |
| **API7: Server-Side Request Forgery (SSRF)** | No server-side fetching of user-supplied URLs (`image_url`, `photo_url`, `file_key` are stored references only). | Validate storage keys/URLs against an explicit allowlist of owned R2/S3 bucket prefixes and permitted MIME types/sizes (`FR-074`). |
| **API8: Security Misconfiguration** | Explicit CORS origins (never `*` with credentials); `.env` excluded from git; strict `pydantic-settings` startup validation; no SQL string interpolation. | Enforce TLS 1.2+/1.3 at reverse proxy, disable `/docs` & `/openapi.json` in production (or gate behind VPN/admin auth), add security headers (`HSTS`, `X-Content-Type-Options: nosniff`). |
| **API9: Improper Inventory Management** | All routes versioned under `/api/v1`; dev-only scripts isolated in `scripts/`. | Freeze OpenAPI schema snapshot in CI and require explicit review on breaking API changes. |
| **API10: Unsafe Consumption of APIs** | UPI webhook verifies raw-body HMAC-SHA256 (`hmac.compare_digest`), validates exact `Decimal` amount match (logging audit event on mismatch), and enforces idempotency under `FOR UPDATE`. | Enforce strict timeouts, retries with jitter, circuit breakers, and daily gateway reconciliation when live Razorpay/Cashfree, FCM, and Maps adapters are added. |

---

## 3. Accessibility & UX Contract Standards (`NFR-013`, WCAG 2.2 AA)

Although `gharbhojan-api` is a headless backend, its API contracts directly power accessible Android/iOS apps and WCAG 2.2 AA web portals for Admin and Support staff.

### Backend API Contracts for Accessibility
- **Actionable Error Messages:** Every `4xx` response must explain *what* failed and the *next step* in plain language (never raw tracebacks or internal enum errors). Domain rules return `{"code": "STABLE_CODE", "detail": "Human-readable guidance"}` so clients can map announcements cleanly to screen readers (`aria-live="assertive"`).
- **Field-Level Validation Mapping:** Return standard FastAPI/Pydantic `422` `loc` + `msg` structures so web and mobile forms bind errors directly to inputs (`aria-describedby` / `aria-invalid`).
- **Time & Currency Clarity:** Always return ISO-8601 UTC timestamps (`acceptance_deadline_at`, `payment_deadline_at`) and exact 2-decimal INR strings (`"165.00"`) so clients format accessible countdowns and currency readouts consistently.
- **No Color-Only Status Contracts:** Every status field exposes explicit semantic enum values (`waiting_acceptance`, `payment_pending`, `missing_fssai_valid_until`) alongside human-readable event notes so UIs never rely solely on color badges.

### Web Portal Gate (Admin & Support Dashboards — WCAG 2.2 AA)
When building or updating the browser portals, enforce before merge:
- Full keyboard navigability with visible focus rings and zero keyboard traps.
- Color contrast `>= 4.5:1` for normal text and `>= 3:1` for large text and UI controls.
- Semantic landmarks (`<main>`, `<nav>`, `<table>` with `<th scope>`), accessible labels on all form controls/icon buttons, and polite/assertive live regions for order/compliance alerts.
- Automated `axe-core` / Lighthouse accessibility check (`>= 95`, zero critical/serious WCAG 2.2 AA violations).

---

## 4. Automated Testing Gates

| Gate | Command | Passing Criterion |
| :--- | :--- | :--- |
| **Integration Suite (Real Postgres)** | `uv run pytest -v` | 100% pass (currently 30/30); zero xfails or skipped P0 tests. |
| **Migration Round-Trip** | `uv run alembic downgrade -1 && uv run alembic upgrade head` | Zero errors; schema cleanly reversible. |
| **Regression Rule** | Add test in `tests/test_<feature>.py` | Every bug fix or security patch must include a test that fails without the fix and passes with it. |
| **Critical-Path Coverage** | `uv run pytest --cov=app --cov-report=term-missing` | Target: `>= 85%` overall, `>= 90%` on `app/domain/`, `100%` branch coverage on money, webhook HMAC, FSSAI, and `INT-004` privacy paths. |

---

## 5. Linting, Formatting, Type Checking & Security Tooling

Install dev quality tools in `pyproject.toml` (`[dependency-groups].dev`):
```bash
uv add --dev ruff mypy bandit pip-audit pytest-cov
```

### Standard Gate Commands
```bash
# 1. Linting (pyflakes, pycodestyle, isort, bugbear, security rules)
uv run ruff check .

# 2. Formatting check
uv run ruff format --check .

# 3. Static type checking
uv run mypy app

# 4. Python static security scan (SAST)
uv run bandit -r app -ll

# 5. Dependency vulnerability audit (SCA)
uv run pip-audit
```

### Recommended `pyproject.toml` Tool Baseline
```toml
[tool.ruff]
target-version = "py312"
line-length = 120

[tool.ruff.lint]
select = ["E", "F", "I", "B", "UP", "S", "ASYNC"]
ignore = ["S101", "B008"] # Allow assert in tests and FastAPI Depends() defaults

[tool.mypy]
python_version = "3.12"
warn_return_any = true
warn_unused_ignores = true
ignore_missing_imports = true
```

---

## 6. Release & Merge Gate Matrix

| Gate | Local Pre-Commit | PR CI Pipeline | Staging / Production Launch |
| :--- | :--- | :--- | :--- |
| `ruff check` & `ruff format --check` | Required | **Blocking** | **Blocking** |
| `mypy app` | Recommended | **Blocking** | **Blocking** |
| `bandit -r app -ll` & `pip-audit` | Recommended | **Blocking** (High/Critical) | **Blocking** (Zero Critical/High) |
| Secret scan (no `.env`, keys, tokens) | Required | **Blocking** | **Blocking** |
| Alembic `upgrade` + `downgrade -1` + `upgrade` | Required (on schema PRs) | **Blocking** | **Blocking** |
| `uv run pytest -v` (real Postgres + Alembic head) | Required | **Blocking** | **Blocking** |
| OWASP & Invariant Review (`AGENTS.md` §3) | Self-check | Reviewer / QA Agent | Sign-off required |
| Live Adapters (UPI, Refunds, Push, R2/S3) | Stubs allowed | Stubs allowed | **Blocking** (Zero dev stubs) |
| Observability (JSON logs, Sentry, alerts) | Optional | Optional | **Blocking** (`NFR-015`) |
| Backup & Tested PITR Restore (`NFR-010`) | N/A | N/A | **Blocking** |