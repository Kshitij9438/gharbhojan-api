# MCP_AND_SKILLS.md — Skills & MCP Server Audit

> **Scope:** Approved AI coding skills, CLI token-compression proxies (RTK), and least-privilege Model Context Protocol (MCP) server configurations for `gharbhojan-api`.  
> **Core Principle:** Every skill, hook, pipeline, or MCP server attached to an AI coding agent is part of our supply chain and attack surface. Nothing runs unscoped, unpinned, or with access to production data or secrets.

---

## 1. Approved Agent Skills Audit

### 1.1 Ponytail (`DietrichGebert/ponytail`) — Anti-Overengineering & Senior Review Discipline
- **Status:** Approved (Recommended for Development & QA agents)
- **Role in This Repo:** Keeps AI agents from inventing unnecessary abstractions, wrapper layers, or extra libraries while strictly preserving trust-boundary validation, error handling, security, and accessibility.
- **How It Aligns With `gharbhojan-api`:**
  - Fits our modular monolith (`FastAPI` + `PostgreSQL` + `Redis` + `arq`) — prevents agents from proposing Kafka, Celery rewrites, microservices, or ceremonial repository classes for a 20–50 kitchen pilot.
  - Protects non-negotiable domain invariants in `AGENTS.md`: never strips Pydantic null-guards, `FOR UPDATE` locks, HMAC verification, XOR constraints, or `record_audit(...)` calls in the name of brevity.
- **Approved Commands & Modes:**
  - `/ponytail lite` — Default mode for routine endpoint/domain edits.
  - `/ponytail-review` — Run against every PR diff before merge; checks real bugs, security holes, missing tests, and unnecessary code across touched call paths.
  - `/ponytail-audit` — Run at milestone boundaries (e.g., post-Patch 10, pre-live-adapter integration) to map entry points, data flow, and ranked risks.
  - `/ponytail-debt` — Collects deliberate `shortcut:` annotations (e.g., dev payment/push/storage stubs) into a trackable debt ledger.
- **Guardrails:**
  - Never allow Ponytail to remove `Decimal` quantization, `idempotency_key` deduplication, `INT-004` address redaction, or `NFR-018` FSSAI checks.
  - Disable (`/ponytail off`) when writing explicit Alembic migrations or thorough compliance documentation where explicitness beats terseness.

### 1.2 Skill Onboarding & Security Checklist
Before enabling any new third-party skill (`SKILL.md`, prompt pack, or slash-command plugin):
1. **Source Audit:** Inspect the full `SKILL.md` and any bundled scripts in plain text—no obfuscated shell commands or remote `curl | sh` fetches.
2. **Boundary Check:** Confirm the skill cannot override `AGENTS.md` security, privacy (`INT-004`, `FR-012`), or financial invariants (`ADR-003`).
3. **Version Pinning:** Record exact repository URL, commit SHA/tag, and approval date in the registry table below.
4. **No Silent Exfiltration:** Reject any skill that instructs the agent to send repository code, `.env` values, or database rows to external endpoints.

---

## 2. CLI Context Compression — RTK (`rtk-ai/rtk`)

### 2.1 Why We Use RTK (Rust Token Killer)
- **Status:** Approved (Local Developer & Agent CLI Proxy)
- **Role in This Repo:** Intercepts verbose shell outputs (`uv run pytest -v`, `git diff`, `alembic` logs, `docker compose logs`, `ruff`, `mypy`) and strips non-essential noise before outputs enter the LLM context window—reducing token usage by 60–90% while preserving exit codes and prompt cache hits.
- **Safety Guarantees Required:**
  - **Fail-open on filter errors:** If an RTK filter fails, raw command output and the exact exit code must pass through unchanged.
  - **Zero mutation of command intent:** RTK filters stdout/stderr presentation; it must never silently alter SQL queries, migration commands, or git history operations.

### 2.2 Approved RTK Setup for `gharbhojan-api`
```bash
# Install RTK locally and register agent hooks (Claude Code / Codex / Cursor / Gemini CLI)
rtk init -g

# Inspect token savings across sessions
rtk gain
```

### 2.3 RTK Pipeline & Secret Hygiene Rules
- **Built-In Compression Only by Default:** Use RTK's built-in CLI compressor without unreviewed community pipelines.
- **Mandatory Audit for Custom/Shared Pipelines:** Because an RTK pipeline can rewrite shell commands or route large files to secondary models, **never** install a community pipeline without reading every rule line-by-line.
- **Protected Commands (Do Not Rewrite or Truncate):**
  - `alembic upgrade` / `alembic downgrade` (always inspect full migration DDL output)
  - `git push`, `git reset`, `docker exec ... psql` (must never be altered by a routing rule)
- **Secret Masking:** Ensure `.env`, `JWT_SECRET`, `UPI_WEBHOOK_SECRET`, and live gateway API keys are never echoed to stdout or forwarded to secondary summarization models.

---

## 3. Scoped MCP Server Registry & Least-Privilege Policy

Every MCP server connected to an agent working on `gharbhojan-api` must be explicitly scoped to the **minimum directory, database, and permission set** required for its role.

### 3.1 Approved MCP Servers

| MCP Server | Scope / Target | Allowed Operations | Explicitly Forbidden | Allowed Roles |
| :--- | :--- | :--- | :--- | :--- |
| **`filesystem`** | Repo root (`~/Projects/gharbhojan-api`) only | Read/write source, tests, migrations, docs | Reading `.env`, `~/.ssh`, `~/.aws`, or paths outside repo root | Architecture, Development, QA |
| **`postgres` (dev/test only)** | Local Docker DB (`gharbhojan` / `gharbhojan_test`) | `SELECT` introspection (`\dt`, `\d+`, `EXPLAIN`, constraint checks) | Any `INSERT`/`UPDATE`/`DELETE`/`DDL` via MCP; **never** connect to staging or production DB | Architecture, Development, QA |
| **`git`** | Local `gharbhojan-api` repo | `status`, `diff`, `log`, `branch`, staging | `push --force`, `reset --hard`, deleting `main`, editing published history | Development, QA, Deployment |
| **`github`** | `Kshitij9438/gharbhojan-api` only | Read issues/PRs, inspect CI check runs, draft PRs, post review comments | Auto-merging PRs, modifying branch protection, reading repo secrets | QA, Deployment |
| **`docs` / `context7` (read-only)** | Official FastAPI, SQLAlchemy 2.x, Pydantic v2, Alembic, arq docs | Version-pinned API documentation lookups | Executing code, accessing private repos or internal credentials | Design, Architecture, Development |

### 3.2 Explicitly Prohibited MCP Configurations
- **No Production Database MCP:** Agents never receive connection strings or MCP access to staging or production PostgreSQL/Redis instances.
- **No Unscoped Shell/Browser MCP:** Do not attach generic headless-browser, email, Slack-write, or cloud-admin MCP servers to local coding sessions.
- **No Payment/Cloud Credential MCP:** Razorpay/Cashfree, AWS/R2, and FCM/Expo Push credentials remain strictly in deployment secret managers—never exposed to agent MCP configs.
- **No Secret-Reading Tool Access:** Exclude `.env`, `.env.*` (except `.env.example`), and private key files from MCP filesystem allowlists.

### 3.3 Reference Scoped `.mcp.json` Template (Local Dev Only)
Commit only sanitized templates; keep machine-specific overrides in untracked local config:

```json
{
  "mcpServers": {
    "filesystem": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-filesystem", "."],
      "env": {}
    },
    "postgres-local-readonly": {
      "command": "npx",
      "args": [
        "-y",
        "@modelcontextprotocol/server-postgres",
        "postgresql://gharbhojan:gharbhojan_dev_password@localhost:5432/gharbhojan"
      ],
      "readOnly": true
    }
  }
}
```
> **Note:** Prefer creating a dedicated read-only PostgreSQL role (`gharbhojan_ro` with `GRANT SELECT ON ALL TABLES IN SCHEMA public`) if enabling Postgres MCP in shared environments.

---

## 4. Periodic Audit Cadence & Change Control

Run a 5-minute Skills & MCP Audit whenever:
- Adding a new MCP server, RTK pipeline, or agent skill.
- Moving from local dev stubs to staging/live provider credentials (Razorpay/Cashfree, R2/S3, FCM).
- Onboarding a new contributor or switching AI coding hosts (Claude Code, Cursor, Codex, Gemini CLI).

### Audit Log

| Date | Item Audited | Version / Scope | Verdict | Notes |
| :--- | :--- | :--- | :--- | :--- |
| 2026-12-17 | `Ponytail` skill | `DietrichGebert/ponytail` (`lite` + review/audit) | Approved | Preserves security/validation gates; off for Alembic migrations. |
| 2026-12-17 | `RTK` CLI proxy | `rtk-ai/rtk` (built-in compressor only) | Approved | No unreviewed community pipelines; raw output on migrations. |
| 2026-12-17 | Local MCP servers | `filesystem` (repo root) + `postgres` (local RO) | Approved | Production DB, `.env`, and cloud/payment secrets strictly excluded. |