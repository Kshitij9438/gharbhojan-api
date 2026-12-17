# /references/ — Verified Technical Specs & Ground-Truth Documentation

> **Purpose:** Curated, repository-verified reference documents that ground both human engineers and AI coding agents in exact system contracts, state transitions, financial rules, and external framework conventions.  
> **Rule:** Never treat external memory or stale chat transcripts as ground truth when a file in `/references/` or the codebase says otherwise. Update these files in the same PR whenever a migration, endpoint, or invariant changes.

---

## Directory Structure

```text
references/
├── README.md                          # This index and verification policy
├── DOMAIN_STATE_MACHINES.md           # Verified lifecycles, lock order, timers & worker jobs
├── API_CONTRACT_SUMMARY.md            # Verified /api/v1 endpoints, RBAC matrix, privacy & webhook spec
├── FINANCIAL_AND_COMPLIANCE_RULES.md  # Verified Decimal INR math, ledger idempotency, COD & FSSAI rules
└── srs/                               # Place canonical product SRS exports here (e.g., SRS_v1.1.md)
```

---

## Verification & Maintenance Rules

1. **Code-Verified Only:** Every enum value, endpoint path, HTTP status code, constraint name, and worker job listed in `/references/` must match the live codebase at current Alembic `head` (`a7b8c9d0e1f2`).
2. **External Docs Policy:** For framework APIs (FastAPI, SQLAlchemy 2.x Async, Pydantic v2, Alembic, `arq`, `pwdlib`), check pinned versions in `pyproject.toml` / `uv.lock` and verify against official documentation before adopting new syntax or flags.
3. **SRS Traceability:** Keep the approved SRS baseline in `references/srs/` (read-only archive). Record any intentional implementation defaults for Open Decisions (`OQ-001`–`OQ-020`) in `DECISIONS.md`, not by silently editing archived SRS files.
4. **PR Drift Check:** Any PR modifying `app/models/`, `app/api/v1/`, `app/domain/`, or `app/workers/tasks.py` must update the corresponding reference file here and verify `uv run pytest -v` passes 100%.

---

## Verified Runtime Versions & Official References

| Dependency | Repo Role | Official Reference |
| :--- | :--- | :--- |
| Python `3.12+` | Runtime (`uv` managed) | https://docs.python.org/3.12/ |
| FastAPI | Async HTTP framework & DI | https://fastapi.tiangolo.com/ |
| Pydantic v2 | Request/response schemas & settings | https://docs.pydantic.dev/latest/ |
| SQLAlchemy 2.x Async | ORM, `AsyncSession`, `FOR UPDATE` | https://docs.sqlalchemy.org/en/20/orm/extensions/asyncio.html |
| Alembic | Linear schema & data migrations | https://alembic.sqlalchemy.org/en/latest/ |
| PostgreSQL 16 | Primary transactional store & outbox | https://www.postgresql.org/docs/16/ |
| `arq` + Redis 7 | Deferred timers, async jobs & cron | https://arq-docs.helpmanual.io/ |
| `pwdlib[argon2]` + PyJWT | Password hashing & HS256 JWT auth | https://frankie567.github.io/pwdlib/ |