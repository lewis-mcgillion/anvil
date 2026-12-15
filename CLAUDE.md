# Anvil

Reliability, replay and regression testing for AI agents. Python (FastAPI, Pydantic,
SQLAlchemy, asyncpg), PostgreSQL, and a React + TypeScript dashboard.
This file is a map. The detail lives in `docs/`.

## The one command

`scripts/verify.sh` builds and typechecks the dashboard, compiles the Python packages,
runs the Python tests, and scans for secrets. It creates `.venv` on first run.
CI runs the same script in the required `verify` check. A change is done only when it exits 0.
Postgres tests skip without `ANVIL_TEST_DATABASE_URL`. CI runs them, so `verify` still covers them.

## Layout

- `server/` FastAPI service, `anvil_server` package, tests in `server/tests/`
- `sdk/python/` capture SDK (`anvil`, `anvil_schema`), tests in `sdk/python/tests/`
- `web/` dashboard (Vite, React, Playwright), API types generated from `api/openapi.yaml`
- `api/`, `proto/`, `schemas/` contracts. Changing one is a compatibility change.
- `migrations/` SQL, applied in order by `scripts/apply_migrations.py`
- `fixtures/` conformance corpus with canonical hashes. Never edit a published fixture.
- `tests/` cross-package tests

## Read before planning

- `docs/architecture.md` APIs, data contracts, execution models, security controls
- `docs/adr/` decisions that bind the contracts
- `docs/threat-model.md` trust boundaries. Replay must never execute production tools.
- `docs/compatibility.md` what counts as a breaking change
- `docs/learnings/` lessons from earlier factory tickets. Search it for your ticket's key terms.
- `CONTRIBUTING.md` review expectations

## Rules

- Write a failing test first, then make it pass.
- Never delete or skip a test unless the ticket says so.
- Never add a dependency unless the ticket says so. A dependency change updates its lockfile.
- Do not edit `.github/`, `.claude/`, `CLAUDE.md`, `factory.config.json`, or `scripts/verify.sh`.
