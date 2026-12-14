# Resilience drill plan (not yet executed)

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

Current status: these drills cannot yet be run end-to-end because the
isolated supervisor, live broker and complete Compose deployment are not
implemented. A table of expectations is not evidence they pass; do not
promote this checklist to a release gate until actual logs and metrics from
automated drills have been collected.

Exception: the worker-crash drill is exercised in CI against real PostgreSQL
by `server/tests/test_postgres_job_queue.py`.
`test_killed_seal_worker_restart_seals_once` sends SIGKILL to a real
`python -m anvil_server.worker` process after it has claimed a seal job and
while it waits inside the seal transaction. The test backdates the lease
expiry instead of waiting out the 30-second lease. After `recover_expired`,
the job is `queued` with outcome `interrupted` after 1 attempt and no
recording exists. A restarted worker then seals the run exactly once, and
the job ends `succeeded` after 2 attempts. The killed worker's lease token
can no longer complete the job.
`test_interrupted_attempt_preserves_charged_evidence` stops a paid attempt
after its evidence is persisted but before the job completes. The evidence
row and its checksum survive lease recovery and the retry claim unchanged.
These tests do not record platform, memory or recovery-time evidence, so
they are not an entry for the inventory below.

After collecting real synthetic-environment logs, create a JSON inventory with
one entry per drill: `drill`, `passed`, `revision`, `platform`, `evidence_path`,
`orphan_runners`, and `peak_memory_bytes`. Run
`python scripts/verify_failure_drills.py <inventory.json>` to reject missing,
failed, duplicate or unbounded results. This structural check does not verify
the contents of external logs or replace manual review of drill evidence.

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
