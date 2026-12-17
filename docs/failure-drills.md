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

All six drills have been executed once, in one environment, and all six
passed. `python scripts/verify_failure_drills.py docs/release/failure-drills.json`
accepts the inventory. One environment is not two, and these runs are not a
release gate; see [readiness](release/readiness.md).

| Drill | Status | Test | Evidence |
|---|---|---|---|
| Database outage | passed | `server/tests/test_postgres_failure_drills.py::test_database_outage_fails_explicitly_and_recovers` | [database_outage.json](release/drills/database_outage.json) |
| Disk full | passed | `server/tests/test_postgres_failure_drills.py::test_disk_full_fails_explicitly_without_a_corrupt_manifest_and_recovers` | [disk_full.json](release/drills/disk_full.json) |
| Worker crash | passed | `server/tests/test_postgres_job_queue.py::test_killed_seal_worker_restart_seals_once` | [worker_crash.json](release/drills/worker_crash.json) |
| Broker outage | passed | `server/tests/test_broker_outage_drill.py::test_refused_provider_is_metered_once_per_dispatch_without_fallback` | [broker_outage.json](release/drills/broker_outage.json) |
| High load | passed | `server/tests/test_postgres_failure_drills.py::test_capture_overload_throttles_with_retry_after_and_bounded_memory` | [high_load.json](release/drills/high_load.json) |
| Cancellation | passed | `server/tests/test_postgres_failure_drills.py::test_cancelled_reexecution_stops_its_runner_and_reclaims_the_socket` | [cancellation.json](release/drills/cancellation.json) |

### Environment

Every record was written by the drill test itself (`ANVIL_DRILL_EVIDENCE_DIR`)
on 2026-12-17, at commit `5be8094`, each drill in its own pytest process run
as root, against a freshly initialised PostgreSQL that no other job used:

- a 4 vCPU cloud development container, `Intel(R) Xeon(R) Processor @ 2.30GHz`,
  16 GiB RAM (`MemTotal: 16473152 kB`), Linux kernel `6.18.44-fc-v2771`,
  Ubuntu 24.04.5 LTS;
- Python 3.13.18; the API images use Python 3.12;
- PostgreSQL 16.15 from Ubuntu packages, on localhost port 5433. Compose and
  CI use PostgreSQL 18, so these results are not on the supported major
  version;
- no Docker daemon, so no runner container (see Cancellation).

Each record holds, under `environment`, the host it ran on, the user ID, the
command line of the pytest process that produced it (`command`, read from
that process's own arguments) and the drill settings it read from the
environment (`settings`), with passwords replaced by `***` in these forms:
URL user info, `password=` in a URL query or libpq DSN, and `NAME=value`
assignments such as `PGPASSWORD=` whose name is letters and underscores
ending in password, passwd, pwd, secret or token. Other forms (for example
`curl -u user:pass`, or an unencoded `@` or space in URL user info) are not
masked, so keep drill settings to plain database URLs and `pg_ctl` commands. So the
outage record holds the `pg_ctl` stop and start commands, and the disk-full
record's `fill.volume` holds the capped volume's filesystem and size. Peak
memory is the high-water mark of the pytest process that ran the drill
(which also hosts the API in the outage, disk-full, load and cancellation
drills) or of its child processes, whichever is larger. `orphan_runners`
counts child processes still alive when the drill ends.

### Outcomes

- **Database outage.** After one accepted batch, the drill stops PostgreSQL
  with `pg_ctl stop -m fast`. Ingest, seal and readiness each answer 503
  `not_ready`, and the run is not sealed. The first retry, 0.16 s after
  the start command was issued, stores the pending batch once (`accepted: 10,
  duplicates: 0`), leaving 20 events in an open run with no recording.
- **Disk full.** The drill moves every table and index into a tablespace on a
  128 MiB tmpfs (`size_bytes: 134217728`) and writes filler rows until
  PostgreSQL reports SQLSTATE 53100 (`could not extend file`). WAL and the
  catalogs are not on that volume, so the server stays up. A 100-event batch
  of 2 KiB messages is refused with HTTP 500 `internal`, the server log names
  `DiskFullError`, and nothing of the batch is stored. A seal job queued
  before the disk filled ends `failed` (`unexpected OperationalError`),
  leaving its run `open` with no recording. Readiness still answers 200.
  Resident memory went from 117 MB to 120 MB. After the filler is dropped,
  the refused batch is stored once 0.06 s later, both runs seal once, and
  each stored manifest's SHA-256 matches its recorded hash; the record holds
  both checks (`after_free.manifest` and `during_full_disk.queued_seal.manifest`).
  Every check runs inside the drill, so a failing one records `passed: false`.
  A seal whose writes still fit in pages already allocated can succeed on the
  full disk; the test accepts that only with a manifest that verifies. The
  client cannot tell a full disk from any other internal error: there is no
  storage-specific problem code or `Retry-After`.
- **Worker crash.** The test sends SIGKILL to a real
  `python -m anvil_server.worker` that holds the seal lease while it waits
  inside the seal transaction. Lease recovery requeues the job as
  `interrupted` with no recording; a restarted worker seals the run once, the
  job ends `succeeded` after 2 attempts, and the killed worker's lease token
  can no longer complete it. The lease expiry is backdated instead of waited
  out, so the recorded 0.48 s from restart to sealed excludes the 30-second
  lease.
- **Broker outage.** No job dispatches through the model broker yet, because
  the API rejects live re-execution, so the drill calls
  `broker_policy.dispatch_operator_profile` directly. The provider host
  resolves to two addresses and the kernel refuses every connection. An
  unapproved profile is denied before any connection or charge. Each
  approved call is metered once (`model_calls` 1, then 2), tries only the
  first address, fails with `Model provider transport failed` and is not
  retried; nothing is charged in money or output tokens. A third call is
  refused by the two-call budget before it connects.
- **High load.** Eight lanes send 100-event batches of 2 KiB events on a
  5,000 events/s schedule for 2 s against an API allowed one capture
  transaction at a time. The API refused 37 batches with 429 and
  `Retry-After: 1`; each lane waited and retried, and all 10,000 events were
  stored exactly once, in 10.6 s (948 events/s). The resident memory of the
  process running client and API went from 113 MB to at most 128 MB. This is
  a ceiling over a short drill, not proof that memory stays bounded for hours.
- **Cancellation.** A re-execution job runs a synthetic runner
  (`server/tests/synthetic_runner.py`): the real supervisor, socket, fixture
  service and every isolation check on the launch, but a local process in
  place of `docker run`, because the container had no Docker daemon. The
  sandbox identity the socket is chowned to is the drill's own user (here
  `0:0`) instead of production's `65534:65534`, so the drill takes the same
  path as root or not and runs in CI's non-root PostgreSQL job. The runner
  receives its first model response from the recording and then waits on a
  tool step (a child process). Cancelling the job through
  `POST /v1/projects/{id}/jobs/{job}:cancel` answers `cancelling`; the
  attempt notices the cancel at its next one-second poll (#462), and the
  runner and its tool are gone 0.94 s after the cancel, within the 10-second
  target. The job ends `cancelled`/`cancelled` with one `cancelled` attempt,
  and the supervisor socket directory is removed. The heartbeat-only detection
  and the `asyncio.Server.wait_closed()` hang that made this drill fail before
  #463 are fixed on main.

### Running the drills

The Postgres drills need `ANVIL_TEST_DATABASE_URL`. The outage drill also
needs both `ANVIL_DRILL_DATABASE_STOP` and `ANVIL_DRILL_DATABASE_START`, shell
commands that stop and start that PostgreSQL; it skips unless both are set.
The disk-full drill needs `ANVIL_DRILL_ADMIN_DATABASE_URL`, a superuser
connection, and `ANVIL_DRILL_CAPPED_DIRECTORY`, an empty directory on a small
filesystem (such as a tmpfs) owned by the database server's user, and skips
without them. Run each drill in its own pytest process with
`ANVIL_DRILL_EVIDENCE_DIR` set, then build the inventory from the records it
writes. CI's non-root PostgreSQL job runs the worker-crash, high-load and
cancellation drills, and the server test job the broker-outage drill, all
without `ANVIL_DRILL_EVIDENCE_DIR`; no CI job runs the outage or disk-full
drills, or writes or verifies the recorded evidence.

## Inventory and verifier

`docs/release/failure-drills.json` holds one entry per drill, each identical
to its evidence file. Each entry has `drill`, `test`, `passed`, `revision`,
`platform`, `evidence_path`, `orphan_runners` and `peak_memory_bytes`, plus
`environment`, `duration_seconds` and the test's `observations`. The
verifier names one injector per drill, all in
`server/tests/failure_drills.py`: `stop_database`, `fill_disk`,
`kill_worker`, `refuse_provider`, `drive_capture_load` and `cancel_runner`.
`python scripts/verify_failure_drills.py <inventory.json>` parses the test an
entry names and rejects the entry if that test does not exist or never calls
its drill's injector, so a test that never causes the failure cannot stand
in for the drill. It also rejects missing, failed, duplicate or unbounded
results and unsafe evidence paths, naming the drill. It does not judge
whether the test's assertions are sufficient, or authenticate the records;
that still needs review.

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
