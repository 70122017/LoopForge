# LoopForge

LoopForge is a GEPA-inspired Prompt and `SKILL.md` optimization and evaluation
harness. It runs a reproducible loop of baseline execution, failure analysis,
LLM reflection, local/global mutation, multi-objective evaluation, hard
constraints, Pareto selection, regression checks, and a final locked acceptance
gate.

This repository implements a reflective baseline inspired by GEPA. It does not
claim to be a complete implementation of the GEPA algorithm.

## What is implemented

- Prompt and Skills runs through the same production `LoopRunner`.
- Deterministic family-aware train/validation/locked splits with dataset hashes.
- Raw metric preservation and frozen utility references for comparable
  higher/lower-is-better metrics.
- Weighted cases, hard constraints, Pareto selection, per-case regression gates,
  and multi-round parent/version lineage.
- Token, time, round, and per-round candidate budgets.
- Durable cooperative pause requests and checkpoint resume from the last safe
  round boundary without replaying the baseline or completed rounds.
- Request-scoped model secrets: API keys are never stored in `Run.run_config`.
- FastAPI APIs, SSE progress, and a React UI covering create/run, monitor,
  candidate comparison, and report review.
- Offline end-to-end tests for both Prompt and Skills optimization.

## Architecture

```text
React UI
   │ REST / SSE
FastAPI API
   ├── projects / adapters / connection probe
   ├── tasks / artifacts / datasets
   ├── runs / pause / checkpoint resume
   └── candidates / reports
   │
LoopRunner
   ├── target Adapter
   ├── Evaluator / Judge
   ├── Reflector / Mutator
   ├── hard constraints / Pareto / regression
   └── locked acceptance gate
   │
SQLAlchemy (SQLite locally, MySQL when explicitly enabled)
```

Celery/Redis task definitions are included for deployment. The local one-click
API currently uses an in-process background thread so the demo can run without
Redis; durable production deployment should dispatch the same Runner through the
Celery worker.

## Quick start

Python 3.11+ and Node.js 20+ are recommended.

```bash
python -m pip install -e ".[dev]"
cp .env.example .env
uvicorn apps.api.app.main:app --host 127.0.0.1 --port 8001
```

In another terminal:

```bash
cd apps/web
npm ci
npm run dev
```

Open `http://127.0.0.1:3000`. The Vite development server proxies `/api` and
`/health` to port 8001.

To exercise the complete two-round loop without a network or model key:

```bash
python scripts/run_demo.py
```

For local development, the backend falls back to `sqlite:///./loopforge.db`
unless `LOOPFORGE_USE_MYSQL` is set. MySQL and Redis services are defined in
`infra/docker-compose.yml`.

## Model credentials

Never commit `.env` or paste a key into source code. Preferred environment
variables are:

```ini
LOOPFORGE_GEPA_MODEL_API_KEY=...
LOOPFORGE_TEST_MODEL_API_KEY=...
```

The web form may accept a key for a single active run. The server keeps it only
in a process-local registry, persists only an opaque reference, and expires the
registry entry after one hour by default. If that entry expires or the API
process restarts, checkpoint resume requires the corresponding environment
variable or an external secret manager. Configure the bound with
`LOOPFORGE_RUNTIME_SECRET_TTL_SECONDS`.

Persisted project `adapter_config` rejects password/token/API-key values and API
responses recursively redact legacy sensitive fields. For an authenticated HTTP
target, set `auth_value_env` to a variable whose name starts with
`LOOPFORGE_TARGET_` and provide that variable to the API/worker environment.

Older local databases can be audited and cleaned without printing credentials:

```bash
python -m scripts.scrub_persisted_secrets loopforge.db
python -m scripts.scrub_persisted_secrets loopforge.db --apply
```

The apply command creates a timestamped, sanitized `*.db` backup before
removing legacy credential fields from the live database. Any key that ever
appeared in source code or persisted JSON must still be revoked or rotated at
its provider; local deletion cannot make an already exposed credential safe
again.

## Verification

```bash
pytest -q
ruff check packages apps tests scripts
cd apps/web && npm run build
```

The offline suites do not make network calls. They cover real `LoopRunner`
execution for Prompt and Skills, multi-round lineage, split leakage prevention,
budget enforcement, locked regression rejection, resource cleanup, secret
handling, and checkpoint resume.

## Pause and resume semantics

Pause is cooperative: the API records a durable request, and the Runner stops at
the next safe round boundary after persisting the complete parent, score, budget,
and lineage state. Resume rehydrates existing executions and metric results; it
does not repeat the baseline or completed rounds. External target/LLM calls that
are already in flight are allowed to finish before the pause is acknowledged.

## Current boundary and next phase

Phase 1 proves the optimization and evaluation loop with deterministic offline
targets. Phase 2 should validate effectiveness on a real target application and
compare baseline, manual tuning, and LoopForge across repeated seeds. The first
recommended target is the HireFlow/z-mail extraction and reviewer prompts, using
field F1, evidence coverage, unsupported-field rate, token usage, latency, cost,
and regression safety.

