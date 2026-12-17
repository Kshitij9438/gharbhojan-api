# AGENTS.md — Coding Standards & Engineering Rules

> **Scope:** Authoritative operating contract for all human engineers and AI coding agents working on `gharbhojan-api` (FastAPI + PostgreSQL + Redis + arq).  
> **Precedence:** This file defines *how* we write, review, and ship code. Pair it with `MEMORY.md` (system context), `DECISIONS.md` (architectural history), `WORKFLOWS.md` (pipelines), `docs/STANDARDS_AND_GATES.md` (quality gates), `docs/MCP_AND_SKILLS.md` (tool scoping), `docs/AGENT_ROLES.md` (role handoffs), and `/references/` (verified SRS & specs).

---

## 1. Repository Map & Layer Boundaries

```text
app/
├── api/v1/          # Thin HTTP routers: auth, validation, transaction commit, post-commit job enqueue
├── core/            # Config (pydantic-settings), async DB engine/session, JWT/Argon2 security, audit helper
├── domain/          # Pure business rules, state machines, geo/IST math, dispatch, ledger & subscription hooks
├── models/          # SQLAlchemy 2.x ORM models, enums, indexes, and DB check constraints
├── schemas/         # Pydantic v2 request/response contracts (strict input validation, explicit null guards)
└── workers/         # arq background tasks, timer expirations, outbox recovery & periodic cron sweeps
alembic/versions/    # Reversible schema & data migrations (strict linear chain)
scripts/             # Dev utilities (seed_dev.py only — no stale one-off scripts)
tests/               # Async pytest integration suite running against real PostgreSQL + Alembic head
docs/                # Governance specs (MCP audit, quality gates, 5 agent roles)
references/          # Verified SRS baselines, API contracts, and domain references
```

### Layer Discipline
- **Routers (`app/api/v1/`)** handle HTTP parsing, RBAC via `require_roles(...)`, transaction boundaries (`await db.commit()`), and post-commit job enqueueing. Never duplicate multi-step money or state-transition logic across routers—extract shared logic into `app/domain/`.
- **Domain modules (`app/domain/`)** own deterministic state machines (`order_machine.py`), money/ledger postings (`ledger.py`), subscription lifecycle reconciliation (`subscriptions.py`), proximity dispatch (`dispatch.py`), and IST/geo math (`geo.py`). Domain helpers must never call `db.commit()` directly; the caller owns transaction atomicity.
- **Models (`app/models/`)** enforce invariants at the database layer (foreign keys, `NOT NULL`, partial unique indexes, XOR check constraints). Never rely solely on application-level checks for concurrency-critical invariants.
- **Schemas (`app/schemas/`)** define explicit API boundaries. Never return ORM objects containing sensitive fields (`password_hash`, unredacted `file_key`, doorstep addresses) without role-appropriate response schemas or serializers.

---

## 2. Python & FastAPI Coding Standards

- **Runtime & Packaging:** Python `3.12+` managed strictly via `uv` (`uv run`, `uv add`, `uv sync`). Never commit virtual environments or `.env` files.
- **Typing:** Use modern PEP 604 union syntax (`X | None`, `list[str]`, `dict[str, int]`) and `Mapped[...]` SQLAlchemy 2.x annotations everywhere. Avoid bare `Any` unless interfacing with untyped third-party clients.
- **Async Everywhere:** All DB I/O uses `AsyncSession` + `asyncpg`; all Redis/queue I/O uses `redis.asyncio` / `arq`. Never run blocking network or file I/O inside FastAPI async handlers.
- **Error Semantics:**
  - Raise `DomainRuleError(code, message, status_code)` for business rule violations so clients receive structured `{"code": ..., "detail": ...}` payloads.
  - Use `400` for invalid domain inputs, `401` for invalid/inactive auth or bad webhook HMAC, `403` for RBAC/ownership/suspended-account denials, `404` for missing resources, `409` for state-machine or capacity conflicts, and `422` for schema/validation failures.
- **PATCH Safety:** Every partial-update schema using `exclude_unset=True` must explicitly reject `None` for non-nullable DB columns via `@model_validator(mode="after")` checking `self.model_fields_set`. A `PATCH` payload with `{"required_field": null}` must return `422`, never a Postgres `500`.

---

## 3. Non-Negotiable Domain Invariants

Any change touching orders, payments, subscriptions, delivery, or compliance **must** preserve these rules:

### Money, Ledger & Refunds
1. **Decimal-Only INR Math:** Use `Decimal` with `ROUND_HALF_UP` to `Decimal("0.01")` for every monetary calculation. Never use `float` for prices, commissions, fees, or refunds.
2. **Earned-on-Delivery Accounting:** Never credit a kitchen's ledger upfront on `FULL_PLAN` subscription purchase. Credit `1/N` per meal only upon delivery (or explicit no-refund close) via `app/domain/ledger.py`.
3. **Ledger Idempotency & Separation:** Every automated `KitchenLedgerEntry` must carry a deterministic `idempotency_key` (unique in Postgres). Keep `customer_meal_subscription` entries strictly separate from `kitchen_platform_fee` entries.
4. **Refund Safety:** Every `Payment` and `Refund` must satisfy the database XOR constraint (`exactly one` of `order_id`, `subscription_id`, `fulfilment_id`). Cap cumulative partial refunds using `remaining_refundable_amount()`.
5. **Payment Gate:** Kitchens can never transition an order to `preparing` until UPI is verified server-side via HMAC-signed webhook or COD is validly selected. Client callbacks alone never mark an order paid.

### Time, Concurrency & Durability
6. **Server-Authoritative Clocks:** Store all timestamps in UTC (`DateTime(timezone=True)`). Evaluate operating days, operating hours, FSSAI expiry, and `service_date` strictly in IST (`Asia/Kolkata`) via `app/domain/geo.py`.
7. **Deadlock-Free Row Locking:** Lock mutable aggregates with `SELECT ... FOR UPDATE`. When touching subscriptions and fulfilments together, **always** acquire locks in the order `CustomerSubscription` → `SubscriptionFulfilment`.
8. **Post-Commit Enqueue + Outbox Durability:** Always call `arq.enqueue_job(...)` *after* `await db.commit()`. Every refund (`INITIATED`) and push notification (`QUEUED`) must remain recoverable by `sweep_overdue_timers` if Redis drops between commit and enqueue.
9. **Fail-Closed Scheduling:** Reject unparseable `operating_hours` and empty `operating_days` on write; treat invalid schedules as closed at runtime. Auto-dispatch subscription meals only inside their IST slot lead window when the kitchen is approved, active, open, FSSAI-valid, and operating.

### Privacy, Compliance & MVP Scope Guards
10. **Location Privacy (`INT-004`):** Redact customer doorstep address (`line1`, `landmark`, `lat`, `lng`) to `{area, city, pincode}` for kitchens, unassigned riders, and riders after delivery completion. Full address is exposed only during `partner_assigned` and `picked_up`.
11. **Document & FSSAI Integrity (`FR-012`, `NFR-018`):** Never expose `file_key` or `document_number` in list/queue endpoints; require the audited `/admin/kitchen-applications/{id}/documents` endpoint. On kitchen approval, always overwrite `kitchen.fssai_valid_until` from the verified `fssai_licence` document—never trust owner-entered dates.
12. **Auditable Privileged Actions (`FR-084`):** Every admin or support mutation (config updates, locality edits, approvals, suspensions, FSSAI updates, force-cancels, undeliverable attributions, dispute refunds, ledger adjustments, payouts, and support lookups) must call `record_audit(...)` in the same transaction.
13. **Explicit MVP Exclusions:** Do **not** add customer-side dish customization/free-text cooking notes, public kitchen-owner review replies, multi-kitchen carts, or multi-kitchen-per-owner support without an approved SRS change request.

---

## 4. Database Migration Rules

- **Linear Alembic History:** Never edit an already-applied production migration; create a new revision chained to current `head`.
- **Reversibility:** Every migration must implement both `upgrade()` and `downgrade()` and be verified locally with:
  ```bash
  uv run alembic upgrade head
  uv run alembic downgrade -1
  uv run alembic upgrade head
  ```
- **No Unverified Compliance Backfills:** Data migrations must never fabricate compliance metadata (such as synthetic FSSAI expiry dates). Route non-compliant records to an audited admin review queue instead.

---

## 5. Agent Execution Protocol

1. **Read Before Writing:** Inspect `MEMORY.md`, `DECISIONS.md`, and the exact target files before proposing edits. Never assume schema columns or enum values from memory.
2. **Scoped Changes Only:** Modify only files required for the active task. Do not perform unrequested refactors or reformat unrelated modules.
3. **Test Every Fix:** Every bug fix or new feature must ship with an automated async test in `tests/` that fails before the fix and passes after it against real PostgreSQL.
4. **Verify Before Declaring Done:** Run the full test suite (`uv run pytest -v`) and migration checks before committing. Report exact commands and observed outputs—never claim tests passed without running them.
5. **Escalate Open Decisions:** If a task requires changing an unresolved business policy (`OQ-001`–`OQ-020` in `DECISIONS.md`), document the chosen default explicitly and flag it for stakeholder sign-off.