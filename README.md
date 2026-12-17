# LoopForge

**2026-12-17 项目存档**　[进度、实验证据与已知限制](docs/checkpoints/2026-12-17/README.md) · [下一阶段可直接执行的开发 Prompt](docs/prompts/evaluation-sprint-01.md)

下一阶段优先比较同一模型在 API 直答与 Harness 中的任务表现、成本和稳定性，并测量 Prompt 与 Skill 改版带来的变化。支撑位与阻力位识别只作为一套可替换的测评题。下文介绍当前已有的优化引擎和邮件试验。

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

From the project root, create a virtual environment on first setup:

```bash
python -m venv .venv
.venv/bin/python -m pip install -e ".[dev]"
test -f .env || cp .env.example .env
.venv/bin/python -m uvicorn apps.api.app.main:app --host 127.0.0.1 --port 8001 --env-file .env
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

Restart the API after updating `.env`. In the web form, set API Base and model
name to match the provider that issued the key, and leave the key field empty
to use the server environment. The `LLM Classifier` target uses
`LOOPFORGE_TEST_MODEL_API_KEY`.

The web form may accept a key for a single active run. The server keeps it only
in a process-local registry, persists only an opaque reference, and expires the
registry entry after one hour by default. If that entry expires or the API
process restarts, checkpoint resume requires the corresponding environment
variable or an external secret manager. Configure the bound with
`LOOPFORGE_RUNTIME_SECRET_TTL_SECONDS`.

`scripts/run_demo_real.py` uses the process environment. Set
`LOOPFORGE_GEPA_MODEL_API_BASE`, `LOOPFORGE_GEPA_MODEL_NAME`, and
`LOOPFORGE_GEPA_MODEL_API_KEY` there before running it. It stores only the
credential's environment variable name in the run.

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

The offline optimization loop is implemented. The first Phase 2 mail pilot
used real model calls on synthetic inputs. Both optimizers selected the original
prompt, and the human arm was missing. The next milestone is a standalone
evaluation path for comparing fixed model, prompt, skill and harness versions.
The evaluation CLI described in the sprint prompt is planned work.

### z-mail-agent pilot

The pilot uses the sibling `z-mail-agent` checkout as a read-only source. It
freezes one extraction prompt and a small split of the existing synthetic mail
fixtures, and compares the original, an optional human-edited variant, native
LoopRunner, and official GEPA 0.1.4. It calls the extraction stage without
starting the mail workflow or using either application's live mailbox.

```bash
.venv/bin/python -m pip install -e ".[dev,phase2]"
.venv/bin/python -m phase2.pilot
.venv/bin/python -m phase2.pilot --live --confirm-cost
```

The first run uses deterministic, offline model substitutes. The last command
uses `LOOPFORGE_GEPA_MODEL_API_KEY` with official DeepSeek and stops at the
configured 64-request ceiling. Pass `--manual-prompt` with a human-authored
variant using only development feedback, or leave the human arm pending.
Use `--zmail-root` to point to another checkout. Results under `phase2_runs/`
include split and prompt hashes, optimizer candidates, scores, model usage,
and a Markdown comparison. The one-seed, four-case final set is a pilot.

The follow-up requires the original local run directory and a separately
authored manual prompt. Neither is included in this checkout. The tracked
`phase2/manual_prompt_draft.md` is an AI-assisted development draft.
Use `--previous-run` with the directory of the first live run and provide
`--manual-prompt` to run all four arms on the remaining, unseen holdout cases.
The first run's final cases are scored separately as regression cases. The
follow-up retains the initial development split and reports company recall,
misses, and false positives alongside overall field F1.

```bash
.venv/bin/python -m phase2.pilot --live --confirm-cost \
  --previous-run phase2_runs/live-20261203T055306592284Z \
  --manual-prompt phase2/manual_prompt.md
```

