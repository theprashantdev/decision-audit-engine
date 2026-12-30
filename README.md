# Decision Audit Engine

**Tamper-evident decision logging API with serialized SQLite hash chaining, externally retained checkpoint verification, and explicit escalation thresholds.**

[Quick Start](#offline-deterministic-demonstration) · [Demo Output](#captured-demo-output) · [Architecture](#architecture) · [CI Evidence](#verification-evidence) · [Limitations](#known-limitations)

> **Scope & Status:** This repository provides a **tamper-evident** (not immutable) SQLite-backed decision log with API-key authentication and automated verification tests. It is **not** claimed to be enterprise-ready or compliant with any specific regulatory framework.

## Problem Solved

Teams recording automated or model-assisted decisions often append rows without integrity chaining, persist malformed provider responses, treat `threshold: 0.0` as falsy, store raw sensitive prompts by default, or assume a hash chain inside a mutable database prevents rollback/truncation.

### What This Repository Implements & Practical Use Case

For backend services needing verifiable, privacy-minimized decision trails and human-review escalation rules on a single SQLite node, this service implements:

- Constant-time API-key auth on `/api/*` (fails closed with `503` if `API_KEY` is unset).
- Strict JSON (`NaN`/`Infinity` rejected) and exact provider schema validation before any database write.
- Explicit confidence-threshold escalation (honoring `0.0`), serialized `BEGIN IMMEDIATE` appends with WAL + `synchronous = FULL`, and canonical `schema_version = 2` SHA-256 hash chaining.
- External checkpoint export (`/api/audit/checkpoint`) and exact/prefix verification (`/api/audit/verify`) to detect direct tampering *and* history rollback/truncation.
- Versioned Alembic migrations (`0001_legacy_baseline` -> `0002_audit_integrity_v2`) and a credential-free offline demo.

## Architecture

```mermaid
flowchart TD
    REQ["Client (POST /api/decide | GET /api/audit/*)"] --> AUTH["API Key Auth\n(X-API-Key / Bearer, hmac.compare_digest;\n503 if API_KEY unset)"]
    AUTH --> VAL["Strict JSON & Request Validation\n(size caps, reject NaN/Infinity)"]
    VAL --> PROV["Decision Provider\n(DeterministicOfflineProvider or OpenRouter)"]
    PROV --> PVAL["Exact Provider Schema Validation\n(decision, confidence, reasoning -> else 502)"]
    PVAL --> ESC["Threshold Escalator\n(explicit 0.0 honored; confidence < threshold)"]
    ESC --> TX["Serialized SQLite Append\n(BEGIN IMMEDIATE, WAL, synchronous=FULL,\nsingleton chain_state, canonical v2 SHA-256)"]
    TX --> DB["audit_decisions + chain_state\n(SHA-256 prompt/context digests by default)"]
    DB --> VER["GET /api/audit/checkpoint & /api/audit/verify\n(detect row tampering & rollback with external checkpoint)"]
```

## Guarantees and Limitations

### What This Service Verifies and Enforces
- **Authentication boundary:** All `/api/*` endpoints require a matching `X-API-Key` or `Authorization: Bearer` token verified with `hmac.compare_digest`. If `API_KEY` is unset, protected routes fail closed with `503`.
- **Strict input and provider validation:** Requests are size-bounded and parsed with strict JSON (`NaN`/`Infinity` rejected). Provider responses are validated against an exact schema (`decision`, `confidence`, `reasoning`) before anything is written; missing, malformed, or out-of-range outputs return `502` and are never persisted.
- **Explicit escalation thresholds:** `threshold: 0.0` is honored explicitly (never treated as falsy). Escalation triggers strictly when `confidence < threshold`.
- **Canonical versioned serialization (`schema_version = 2`):** Each entry hashes its `schema_version`, monotonic `seq`, `id`, `prev_hash`, authoritative UTC `created_at` timestamp, `prompt_sha256`, `prompt_length`, `context_sha256`, `decision`, `confidence`, `reasoning`, `escalated`, `escalation_reason`, `threshold_used`, and `model_used` using canonical JSON and SHA-256.
- **Serialized appends & database constraints:** SQLite writes run in `BEGIN IMMEDIATE` transactions with `WAL` mode, `synchronous = FULL`, `busy_timeout = 5000`, and a singleton `chain_state` row. Database constraints enforce unique `seq`, unique `prev_hash`, unique `entry_hash`, range checks on `confidence` and `threshold_used`, and contiguous `prev_hash` linkage rules.
- **Atomic rollback & authoritative timestamps:** Any failure before commit rolls back both `audit_decisions` and `chain_state`. The single UTC ISO-8601 timestamp generated inside the append transaction is hashed, stored, returned by `POST /api/decide`, and served by `GET /api/audit/{audit_id}`.
- **Versioned migrations:** Alembic manages schema evolution (`0001_legacy_baseline` -> `0002_audit_integrity_v2`).
- **Privacy minimization by default:** `STORE_RAW_PROMPT` and `STORE_RAW_CONTEXT` default to `false`; only SHA-256 digests and prompt length are stored unless raw storage is explicitly opted in. Structured logs redact sensitive keys and token patterns.
- **Bounded pagination:** Both `/api/audit/history/all` and `/api/audit/escalations/all` require bounded `limit` (`1..200`, default `50`) and `offset` (`>= 0`), returning a paginated envelope (`items`, `total`, `limit`, `offset`, `has_more`, `next_offset`).

### Known Limitations
- **Tamper-evident, not immutable:** A SHA-256 hash chain stored in a mutable database cannot prevent deletion, truncation, or full history rewriting by someone with database write access. Without an **independently retained trusted checkpoint** (`head_seq` and `head_hash` stored outside the database), a rewritten history can appear internally consistent. Use `GET /api/audit/checkpoint` to store checkpoints externally and `GET /api/audit/verify` with `expected_head_seq` and `expected_head_hash` to detect rollback or replacement.
- **Uncalibrated confidence scores:** `confidence` is an uncalibrated model-supplied score in `[0.0, 1.0]`, not a calibrated probability of correctness.
- **Model-provided rationales:** `reasoning` is a model-provided rationale, not proof of internal model reasoning or causal fidelity.
- **Single-node SQLite baseline:** Only SQLite is reproducibly tested and supported in this baseline. PostgreSQL / `asyncpg` support was removed until it can be reproducibly tested in this workflow.
- **Single-key auth model:** One service-level `API_KEY` guards `/api/*` (no multi-tenant RBAC, per-user keys, or rate limiting).
- **Offline deterministic provider:** `PROVIDER_MODE=deterministic` exists solely for credential-free verification and demonstrations; its outputs are rule-based and are **not** evidence of real AI accuracy. It is rejected when `APP_ENV=production`.
- **Legacy v1 hash coverage:** Migrated `schema_version = 1` records retain their original digest, which only covered `{id, decision, confidence, prompt}` plus `prev_hash`.
- **Framework note:** Uses Starlette 1.x directly with pure-Python Pydantic 1.10.27 (instead of older FastAPI pinning vulnerable `starlette < 1.3.1`, and avoiding Rust `pydantic-core` builds on constrained platforms). An OpenAPI 3.0.3 schema is served at `/openapi.json`.

## API Endpoints

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| `GET` | `/` | Public | Minimal service identity |
| `GET` | `/health` | Public | Liveness and schema readiness (`200` / `503`) |
| `GET` | `/openapi.json` | Public | OpenAPI 3.0.3 schema |
| `POST` | `/api/decide` | API Key | Validate input/provider response, escalate if `< threshold`, persist chained record |
| `GET` | `/api/audit/history/all` | API Key | Paginated decision history (`seq DESC`, `limit` 1–200, `offset >= 0`) |
| `GET` | `/api/audit/escalations/all` | API Key | Paginated escalated decisions (`seq DESC`, `limit` 1–200, `offset >= 0`) |
| `GET` | `/api/audit/verify` | API Key | Verify full chain integrity and optional `expected_head_seq`/`expected_head_hash` (`mode=exact\|prefix`) |
| `GET` | `/api/audit/checkpoint` | API Key | Export current `(head_seq, head_hash)` checkpoint for external retention |
| `GET` | `/api/audit/{audit_id}` | API Key | Retrieve a single audit record by ID |

### Authentication
Pass the configured `API_KEY` using either header:
- `X-API-Key: <API_KEY>`
- `Authorization: Bearer <API_KEY>`

If both headers are provided and do not match, the request is rejected with `401`.

## Quick Start

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env
# Edit .env and set API_KEY (and OPENROUTER_API_KEY for PROVIDER_MODE=openrouter)
alembic upgrade head
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

## Offline Deterministic Demonstration

No API keys or network access required (runs migrations on a temporary SQLite database):

```bash
python -m scripts.demo_offline
```

The demo shows unauthenticated rejection (`401`), records normal/escalated/zero-threshold decisions, rejects malformed provider output (`502`), exports a checkpoint, verifies timestamp consistency, detects direct record tampering, and demonstrates why an external checkpoint is required to detect truncated history.

### Captured Demo Output

Excerpt from running `python -m scripts.demo_offline` on commit `885c177` (abbreviated to highlight tamper and truncation detection):

```json
// Step 9: Verify chain after deliberate SQLite UPDATE on seq=2 (detected)
{
  "checkpoint_mode": "exact",
  "checkpoint_verified": true,
  "errors": [
    {
      "audit_id": "aud_ea99be2ad78548eaa629",
      "code": "entry_hash_mismatch",
      "detail": "Record entry_hash does not match canonical v2 digest.",
      "seq": 2
    }
  ],
  "head_seq": 3,
  "record_count": 3,
  "valid": false
}

// Step 10a: Verify truncated history WITHOUT external checkpoint (appears internally valid)
{
  "checkpoint_verified": null,
  "errors": [],
  "head_seq": 2,
  "record_count": 2,
  "valid": true
}

// Step 10b: Verify truncated history WITH retained external checkpoint (detected)
{
  "checkpoint_mode": "exact",
  "checkpoint_verified": false,
  "errors": [
    {
      "audit_id": null,
      "code": "checkpoint_mismatch",
      "detail": "Observed head (2, 36448b6d4d353ce578024d41431830eb6325f1da555b774952293a514ffaa4df) does not match expected exact checkpoint (3, 62d04994446ff0b6b70d7bde0c828eab0862dfedd3e6085460d5fd241de29e17).",
      "seq": 2
    }
  ],
  "head_seq": 2,
  "record_count": 2,
  "valid": false
}
```

## Verification Evidence

Latest verified `main`-branch GitHub Actions run: [CI Run #52747292320](https://github.com/theprashantdev/decision-audit-engine/actions/runs/52747292320) (commit `885c177`, December 30, 2026, Python `3.12` on `ubuntu-24.04` — passed):

| Check | Result |
|---|---|
| `pip check` / `flake8` / `mypy` | Passed |
| Alembic `upgrade head` -> `downgrade 0001_legacy_baseline` -> `upgrade head` | Passed |
| `pytest --tb=short -v` | **54 passed in 1.49s** |
| `python -m scripts.demo_offline` | Passed |
| `pip-audit -r requirements.txt` | `No known vulnerabilities found` |
| `docker build -t decision-audit-engine:ci .` | Passed |

## Verification Commands

```bash
pip check
flake8 app tests scripts migrations
mypy app tests scripts
DATABASE_URL=sqlite:///$TMPDIR/mig_check.db alembic upgrade head
pytest --tb=short -v
python -m scripts.demo_offline
pip-audit -r requirements.txt
docker build -t decision-audit-engine:ci .
```

## Project Structure

```
decision-audit-engine/
├── app/
│   ├── core/
│   │   ├── config.py          # Validated env settings loader
│   │   ├── errors.py          # Typed errors and stable public codes
│   │   ├── logging.py         # Structured JSON logging with redaction
│   │   └── security.py        # Constant-time API key auth boundary
│   ├── db/
│   │   ├── integrity.py       # Canonical JSON, SHA-256, UTC timestamps, v1/v2 digests
│   │   ├── models.py          # SQLAlchemy models + uniqueness/check constraints
│   │   ├── repository.py      # Serialized BEGIN IMMEDIATE append, pagination, verify, checkpoint
│   │   └── session.py         # SQLite engine PRAGMAs and Alembic helper
│   ├── engine/
│   │   ├── decider.py         # Strict OpenRouter provider + offline deterministic provider
│   │   ├── escalator.py       # Explicit threshold logic (including 0.0)
│   │   └── schemas.py         # Strict JSON and provider output validation
│   ├── main.py                # Starlette 1.x app, routes, middleware, OpenAPI schema
│   └── schemas.py             # API request/response models
├── migrations/
│   ├── env.py
│   └── versions/
│       ├── 0001_legacy_baseline.py
│       └── 0002_audit_integrity_v2.py
├── scripts/
│   └── demo_offline.py        # Credential-free end-to-end demonstration
├── tests/
│   ├── conftest.py
│   ├── test_api_auth_and_validation.py
│   ├── test_migrations.py
│   └── test_persistence_and_integrity.py
├── alembic.ini
├── Dockerfile
├── pyproject.toml
├── requirements.txt
└── requirements-dev.txt
```

## Existing External Deployment Note

Previous revisions of this README referenced `https://decision-audit-engine-1.onrender.com`. That external deployment is not updated automatically by local commits and has not been modified or verified as part of this local engineering upgrade.

## License

MIT © [Prashant Kumar](https://github.com/theprashantdev)
