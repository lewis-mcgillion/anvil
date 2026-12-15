# Resilience drills

Run these exercises only in disposable test infrastructure with synthetic
fixtures and zero production credentials. For every drill, record software
revision, host/platform, workload size, observed error/outcome, recovery time,
runner/container counts and memory high-water mark. Abort if isolation cannot
be verified or an irreversible operation would target real data.

| Drill | Injection | Required evidence | Stop condition |
|---|---|---|---|
| Database outage | Stop synthetic PostgreSQL while ingesting | Explicit unavailable error, no false seal, healthy retry after restore | Any successful mutation without durable receipt |
| Disk full | Fill capped disposable database volume | Storage error, bounded queue/memory, no corrupt manifest | Unbounded memory or missing failed state |
| Worker crash | Kill worker with leased seal job | Expired lease recoverable, one sealed recording, stale worker fenced | Duplicate immutable recording |
| Broker outage | Refuse fake-provider connections | No paid call before dispatch; charged attempts evidenced after dispatch | Network fallback or unmetered call |
| High load | Send bounded 1k events/sec synthetic batches | Measured 429/Retry-After, finite backlog and memory | Queue growth without limit |
| Cancellation | Cancel isolated synthetic runner during model/tool wait | Terminal cancelled status, no orphan process or UDS | Process survives cancellation timeout |

## Status

Three of the six drills run in CI and have recorded evidence. Three have
never been executed, so the inventory is incomplete and
`python scripts/verify_failure_drills.py docs/release/failure-drills.json`
fails, naming them.

| Drill | Status | Test | Evidence |
|---|---|---|---|
| Database outage | passed | `server/tests/test_postgres_failure_drills.py::test_database_outage_fails_explicitly_and_recovers` | [database_outage.json](release/drills/database_outage.json) |
| Worker crash | passed | `server/tests/test_postgres_job_queue.py::test_killed_seal_worker_restart_seals_once` | [worker_crash.json](release/drills/worker_crash.json) |
| High load | passed | `server/tests/test_postgres_failure_drills.py::test_capture_overload_throttles_with_retry_after_and_bounded_memory` | [high_load.json](release/drills/high_load.json) |
| Disk full | not executed | none | none |
| Broker outage | not executed | none | none |
| Cancellation | not executed | none | none |

The `failure-drills` job in `.github/workflows/benchmarks-and-install.yml` runs
each drill test in its own pytest process against PostgreSQL 18, with
`ANVIL_DRILL_EVIDENCE_DIR` set, and uploads one evidence record per drill.
`docs/release/failure-drills.json` is the inventory built from those records;
each entry is identical to its evidence file. Peak memory is the high-water
mark of the pytest process that ran the drill (which also hosts the API in the
outage and load drills) or of its child processes, whichever is larger.
`orphan_runners` counts child processes still alive when the drill ends.

DRILL_OUTCOMES

## What is not yet exercised

- **Disk full.** Nothing fills a capped database volume. The CI database is a
  service container whose storage the test cannot cap.
- **Broker outage.** The broker refuses and bounds provider calls in unit
  tests (`server/tests/test_broker_policy.py`), but no job dispatches through
  it to a fake provider whose connections the drill could refuse.
- **Cancellation.** `benchmarks/runner_latency.py` cancels 50 real runner
  containers per CI run and fails if a container survives, but it does not
  check a terminal `cancelled` job status or the supervisor socket, so it is
  not this drill.

## Inventory and verifier

Each inventory entry has `drill`, `test`, `passed`, `revision`, `platform`,
`evidence_path`, `orphan_runners` and `peak_memory_bytes`. Every drill has one
injector in `server/tests/failure_drills.py`: `stop_database`, `fill_disk`,
`kill_worker`, `refuse_provider`, `drive_capture_load` and `cancel_runner`.
`scripts/verify_failure_drills.py` parses the test an entry names and rejects
the entry if that test does not exist or never calls its drill's injector, so
a test that never causes the failure cannot stand in for the drill. It also
rejects missing, failed, duplicate or unbounded results and unsafe evidence
paths. It does not judge whether the test's assertions are sufficient; that
still needs review.

## Background job crash and cancellation tests

`server/tests/test_postgres_bundle_retention_jobs.py` runs against real
PostgreSQL and covers the export, deletion and retention jobs that
`python -m anvil_server.worker` serves. Each job writes its result and its
own success in one transaction fenced by the lease token, so:

- a worker whose lease expired mid-export cannot store a second archive, and
  the retry stores exactly one, whose SHA-256 matches the download;
- an export whose manifest or hashes do not verify fails with
  `export integrity check failed` and stores nothing;
- a job cancelled while it runs ends `cancelled` with its lease released,
  with no stored archive and no partial deletion or audit row;
- a reclaimed deletion lease deletes nothing; the retry deletes once.

Leases are backdated rather than waited out, and no process is killed, so
these tests are not inventory entries for the drills above.
