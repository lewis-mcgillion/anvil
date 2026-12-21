# Anvil

Anvil is an open-source reliability, replay and regression-testing platform for AI agents.

**Status:** under development; the [release readiness gate](docs/release/readiness.md) is not met. Production-ready execution and security guarantees are not implemented yet.

The [product initiative](https://github.com/lewis-mcgillion/anvil/issues/1) contains 14 epics and 84 implementation tasks. See [architecture and technical plan](docs/architecture.md) for the APIs, data contracts, execution models, security controls, testing strategy and rollout milestones, plus the [architecture decision records](docs/adr/README.md) and [threat model](docs/threat-model.md) that govern those contracts.

Anvil's primary workflow is to capture a failed Google ADK run, inspect it, safely reproduce it with mocked tool responses and turn the failure into a version-controlled regression test. The runtime uses Python (FastAPI, Pydantic, SQLAlchemy, asyncpg), PostgreSQL and React with TypeScript.

Licensed under Apache-2.0.

## Development

The Python service requires Python 3.12, PostgreSQL 18 and Node.js 20+ for the dashboard.
The server imports the `anvil-schema` distribution from `sdk/python`, so install both:

```bash
pip install ./sdk/python './server[test]'
```

Then run `python -m pytest server/tests` to test the API foundation.
`scripts/verify.sh` builds, typechecks and lints the dashboard, runs its unit tests,
compiles the Python packages, runs the Python tests and scans for secrets; CI runs
it in the required `verify` check. `make test` and `make build` remain available.
Go is not required.
The dependency lockfiles are `sdk/python/requirements.lock` and
`web/package-lock.json`; dependency changes must update the corresponding lockfile.
Apply every SQL file in `migrations/` in the order documented in
`docs/compatibility.md` (`python scripts/apply_migrations.py` applies the pending
ones with `psql`) before starting the API. Set `ANVIL_DATABASE_URL`
to the asyncpg connection URL and `ANVIL_CURSOR_SECRET` to a stable,
random secret of at least 16 characters for cursor continuity across restarts.
For sealing, exports, deletions, retention, comparisons, re-executions and
suite runs, start a Python worker per project with
`ANVIL_WORKER_PROJECT_ID` set to that project's UUID and run
`python -m anvil_server.worker` from the installed `server` package.
Re-execution also needs Docker, root and `ANVIL_RUNNER_SECCOMP_PROFILE`; see
[recorded re-execution](docs/recorded-reexecution.md). Registering an agent
version does not run it.

Capture, PostgreSQL event storage, sealing, immutable recording retrieval,
read-only projection, export and verified import, deletion and retention
workers, comparisons, server-side suite runs and recorded re-execution in the
isolated runner are implemented, and every operation in the frozen
`api/openapi.yaml` contract is routed. Still missing: `createProject` answers
`501 not_implemented`, because projects are provisioned by an operator; the
export `redaction_profile` is unsupported; re-execution accepts only
`model_mode: recorded` without a fault plan, provider profile or initial state,
and does not store the runner's events as a candidate run; comparisons do not
run judges; and the isolated runner is a hardened container for trusted project
code, not a sandbox for hostile code (see the [threat model](docs/threat-model.md)).
The Python service must not be treated as a production replay engine. Replay
must never invoke production tools, and must fail closed if isolation or
fixtures cannot be guaranteed.
