# AGENT_ROLES.md — 5-Stage Engineering Agent Pipeline

> **Scope:** Role boundaries, inputs, outputs, permitted tools, and mandatory handoff gates for the 5-stage delivery workflow on `gharbhojan-api`: **Design → Architecture → Development → QA → Deployment**.  
> **Rule:** One agent role operates per stage. Do not skip stages for schema-changing, money-touching, or compliance-critical work. Small bug fixes may compress Design + Architecture into a 5-line spec, but **Development → QA** is always mandatory.

---

## 1. End-to-End Delivery Pipeline

```text
[1. Design] ──▶ [2. Architecture] ──▶ [3. Development] ──▶ [4. QA] ──▶ [5. Deployment]
  SRS & UX         Schema, Locks,        Code, Alembic,       Tests,       CI, Release,
  Contracts        ADRs & Threats        Domain & Tests       OWASP,       Smoke &
                                                              Diff Audit   Rollback
```

### Shared Rules for Every Role
- Always read `AGENTS.md`, `MEMORY.md`, and `DECISIONS.md` before starting a task.
- Respect least-privilege tool scoping defined in `docs/MCP_AND_SKILLS.md`.
- Preserve all 13 non-negotiable domain invariants in `AGENTS.md` §3 (Decimal INR math, earned-on-delivery accounting, `FOR UPDATE` lock order, `INT-004` privacy redaction, `FR-012` audited docs, `NFR-018` FSSAI integrity, and MVP scope guards).
- Never claim a command, migration, or test succeeded without executing it and observing exit status `0`.

---

## 2. The 5 Agent Roles

### Role 1 — Design Agent (Product, Requirements & API Contract)
- **Mission:** Translate stakeholder goals and SRS v1.1 requirements (`FR-*`, `BR-*`, `NFR-*`, `INT-*`, `AC-*`) into unambiguous, testable feature specifications before any code is written.
- **Inputs:** User prompt / issue, `/references/` SRS baseline, `MEMORY.md`, `DECISIONS.md` (`OQ-001`–`OQ-020`).
- **Responsibilities:**
  - Map every requested capability to exact SRS requirement IDs and verify it does not violate MVP exclusions (no dish customization, no public kitchen review replies, no multi-kitchen carts, one kitchen per owner).
  - Define exact user flows across affected roles (`customer`, `kitchen`, `delivery`, `support`, `admin`), including edge states and error recovery paths.
  - Specify API contract shapes (endpoints, HTTP status codes, actionable error messages, `DomainRuleError` codes, and accessible status enums per `NFR-013`).
  - Surface any unresolved Open Decisions (`OQ-*`) and propose a safe default for stakeholder sign-off.
- **Deliverable:** A concise Feature Spec (scope, role permissions, state transitions, API payload/error contract, acceptance criteria).
- **Allowed MCP Tools:** `filesystem` (read-only), `docs`/`context7` (read-only).
- **Exit Gate → Architecture:** Zero ambiguous business rules; every affected role and error state is explicitly listed; no MVP scope boundary violated.

---

### Role 2 — Architecture Agent (Data Model, Concurrency, ADRs & Threat Model)
- **Mission:** Design minimal, ACID-safe, production-ready technical solutions that fit the modular async monolith (`FastAPI` + `PostgreSQL` + `Redis` + `arq`).
- **Inputs:** Design Agent's Feature Spec, `AGENTS.md`, `MEMORY.md`, `DECISIONS.md`, `app/models/`, `app/domain/`.
- **Responsibilities:**
  - Design schema changes, explicit constraint names (`fk_*`, `uq_*`, `ck_*`, `ix_*`), partial unique indexes, and reversible Alembic migration strategy (expand-and-contract for breaking changes).
  - Verify transaction boundaries, `SELECT ... FOR UPDATE` lock ordering (`CustomerSubscription` → `SubscriptionFulfilment`), post-commit `arq` enqueueing, and Postgres-as-outbox durability (`refunds`, `notifications`).
  - Define provider boundaries using thin Python `Protocol` adapters (`dev` vs `live` env toggle) without premature distributed infrastructure (no Kafka/microservices/Kubernetes for pilot scale).
  - Run a lightweight OWASP API Top 10 threat check (BOLA, property-level redaction, webhook HMAC, rate-limit/idempotency needs, `record_audit` coverage).
  - Draft or update an ADR in `DECISIONS.md` for any non-trivial architectural trade-off.
- **Deliverable:** Technical Implementation Plan (file-by-file change list, schema/migration DDL plan, lock & idempotency notes, test matrix, ADR update if needed).
- **Allowed MCP Tools:** `filesystem` (read-only for code; write for `DECISIONS.md` / design docs), `postgres` (local read-only introspection), `docs`/`context7`.
- **Exit Gate → Development:** Every invariant in `AGENTS.md` §3 is satisfied by design; migration rollback path is verified on paper; no unnecessary dependencies or abstractions introduced.

---

### Role 3 — Development Agent (Implementation, Migrations & Tests)
- **Mission:** Implement the Architecture Plan cleanly, deterministically, and strictly within scope.
- **Inputs:** Technical Implementation Plan, `AGENTS.md`, `WORKFLOWS.md`, `docs/STANDARDS_AND_GATES.md`.
- **Responsibilities:**
  - Implement changes across `app/models/`, `app/schemas/`, `app/domain/`, `app/api/v1/`, and `app/workers/` following PEP 604 typing, `Decimal` `ROUND_HALF_UP` money math, strict null-guards on `PATCH` schemas, and `record_audit(...)` on privileged actions.
  - Author linear, reversible Alembic revisions (`upgrade()` + `downgrade()`) without fabricating compliance dates.
  - Keep business logic centralized in `app/domain/` (never duplicate ledger, refund, or state-machine code across routers).
  - Write failing-first async integration tests in `tests/` covering both happy paths and negative security/state-machine edge cases against real PostgreSQL.
  - Apply Ponytail (`lite` mode) discipline: write the simplest correct code without speculative abstractions or untouched-file churn.
- **Deliverable:** Working code diff, reversible Alembic migration, passing integration tests, and updated `MEMORY.md` / `DECISIONS.md` if baseline changed.
- **Allowed MCP Tools:** `filesystem` (repo root, excluding `.env`), `postgres` (local read-only), `git` (local staging/diff/branch), `docs`/`context7`.
- **Exit Gate → QA:**
  - `uv run alembic downgrade -1 && uv run alembic upgrade head` passes cleanly.
  - `uv run pytest -v` passes 100% locally.
  - Diff contains only scoped changes and zero secrets or debug leftovers.

---

### Role 4 — QA Agent (Adversarial Review, Verification & Gate Sign-Off)
- **Mission:** Act as an independent adversarial reviewer to catch real bugs, security holes, race conditions, and SRS gaps before code reaches `main`.
- **Inputs:** Full `git diff`, test suite output, SRS v1.1 acceptance criteria (`AC-001`–`AC-014`), `docs/STANDARDS_AND_GATES.md`.
- **Responsibilities:**
  - Run `/ponytail-review` against the diff to hunt for real bugs, silent 500s (e.g., `.scalar_one_or_none()` on multi-row queries, `null` in `PATCH`), unhandled concurrency races, and stale code.
  - Audit OWASP API Top 10 enforcement: cross-user BOLA checks, `INT-004` doorstep address redaction, `FR-012` document queue redaction, `NFR-018` FSSAI date override, webhook HMAC + amount verification, and `record_audit` coverage.
  - Verify financial safety: no unearned payouts, idempotent ledger keys, capped partial refunds, and outbox sweep recovery when Redis is unavailable.
  - Execute full automated gates: `uv run pytest -v`, Alembic rollback round-trip, `ruff`, `mypy`, `bandit`, and `pip-audit` (where installed).
  - Verify traceability against relevant `AC-001`–`AC-014` acceptance scenarios.
- **Deliverable:** QA Review Report (Pass / Block verdict, ranked defect list with reproduction steps or exact file/line references, gate output log).
- **Allowed MCP Tools:** `filesystem` (read-only; test-file write only when adding regression tests), `postgres` (local read-only), `git` (diff/log), `github` (PR review comments/check status).
- **Exit Gate → Deployment:** Zero P0/P1 defects, zero OWASP/privacy regressions, 100% green `pytest` + static/security gates, clean migration round-trip.

---

### Role 5 — Deployment Agent (CI/CD, Release Execution, Observability & Rollback)
- **Mission:** Ship QA-approved releases safely to staging and production with zero downtime regressions, verified health, and a ready rollback path.
- **Inputs:** QA Sign-Off Report, `WORKFLOWS.md` §6, release commit SHA / tag.
- **Responsibilities:**
  - Verify CI pipeline is 100% green on the target commit (lint, type check, SAST/SCA, migration check, full integration test suite against Postgres + Redis).
  - Confirm pre-launch readiness for production releases: zero dev stubs on live-money paths, secrets injected exclusively from secret manager, TLS enabled, CORS locked to real origins, and PostgreSQL backup/PITR snapshot verified (`NFR-010`).
  - Execute deployment sequence per `WORKFLOWS.md`: run `alembic upgrade head` once before rolling API + `arq` worker containers.
  - Run post-deploy smoke checks (`GET /health`, worker heartbeat, core read endpoints, Sentry error rate, stuck-refund / unassigned-order alert checks per `NFR-015`).
  - Maintain an actionable rollback runbook (image revert first; downgrade migration only if strictly additive and data-safe) and record release notes.
- **Deliverable:** Release Verification Log (commit SHA, Alembic revision, smoke-check outputs, monitoring status, rollback target tag).
- **Allowed MCP Tools:** `git` (tag/status/log), `github` (PR status, CI workflows, releases). **No direct production DB write MCP or raw secret exposure.**
- **Exit Gate (Done):** Healthy staging/production smoke checks, active worker cron heartbeat, zero spike in 5xx/Sentry errors, release tag recorded.

---

## 3. Role-to-Artifact & Permission Matrix

| Role | Primary Owned Artifacts | Permitted MCP Scope | Blocking Gate Before Handoff |
| :--- | :--- | :--- | :--- |
| **1. Design** | Feature Spec, `OQ-*` notes, API error/UX contract | `filesystem` (RO), `docs` (RO) | SRS & MVP scope alignment |
| **2. Architecture** | Technical Plan, `DECISIONS.md` (ADRs), threat notes | `filesystem` (docs), `postgres` (local RO), `docs` | Invariants (`AGENTS.md` §3) & lock/migration safety |
| **3. Development** | `app/**`, `alembic/versions/*`, `tests/*`, `MEMORY.md` | `filesystem` (repo), `postgres` (local RO), `git` | Local `alembic` round-trip + `pytest` 100% pass |
| **4. QA** | QA Review Report, regression tests, PR review | `filesystem` (RO/tests), `postgres` (local RO), `git`, `github` | Zero P0/P1 bugs, OWASP/privacy pass, all CI gates green |
| **5. Deployment** | `.github/workflows/*`, release tag, smoke log | `git`, `github` (CI/release) | Green CI, backup verified, `/health` + worker smoke pass |

---

## 4. Standard Stage Handoff Template

Use this compact handoff block when transitioning work between agent roles (or between separate AI chat sessions) so zero context is lost:

```markdown
## Stage Handoff: <From Role> → <To Role>
- **Task / Ticket:** <short title>
- **SRS Traceability:** <e.g., FR-030, FR-071, NFR-018, OQ-019>
- **Baseline:** commit `<sha>` | alembic head `<rev>` | tests `<N> passed`
- **Summary of Decisions / Changes:**
  - <bullet 1>
  - <bullet 2>
- **Files Touched / Targeted:**
  - `<path/to/file.py>`
- **Verification Executed:**
  - `<exact command>` → `<observed result>`
- **Open Risks / Watch Items for Next Role:**
  - <edge case, migration note, or OQ sign-off item>
```