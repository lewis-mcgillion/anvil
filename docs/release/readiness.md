# Alpha/beta readiness evidence gate

Status: **not ready**. Never sign or publish a release based only on this
checklist. Evidence must come from executed tests on two independent,
documented self-hosted environments and three synthetic agent workloads.

| Gate | Required proof | Current state |
|---|---|---|
| Synthetic agents | Three different agents capture, seal, replay and compare | Blocked by runner/orchestration #45/#50 |
| Self-hosted installs | Fresh startup in two environments with recorded artifacts | No install recorded on main. `scripts/fresh_install_evidence.py` follows the Compose README from nothing and records each step; it needs Docker and has not been run on main (#193) |
| CI regression path | Baseline passes and deliberate regression fails without secrets | Blocked by suite/CLI #69/#70/#71 |
| Isolation | Production network/tool side effects denied under adversarial probes | Blocked by #45/#83 |
| Security/operability | TLS/OIDC, backup/restore, budgets and incident tests pass | Backup/restore evidence runs in CI and asserts recording, projection and stored suite-result hashes survive restore; re-running a suite after restore needs the runner; blocked by #82/#88/#92 |
| Artifact provenance | Signed artifacts, SBOM and verification | Blocked by #85/#99 |
| Failure drills | All six drills pass with recorded evidence; `scripts/verify_failure_drills.py` accepts the inventory | Executed once at `5be8094` in one container (4 vCPU, 16 GiB, kernel 6.18.44, Ubuntu 24.04.5, Python 3.13.18) on PostgreSQL 16, not 18, with a synthetic runner in place of Docker for cancellation: all six pass and the verifier accepts the inventory. A second environment and PostgreSQL 18 runs remain (#193); see [failure-drills.md](../failure-drills.md) |
| Benchmarks | Each target in `docs/architecture.md` measured with raw results and hardware | Ingest and SDK hot-path harnesses exist. One SDK hot-path run in one container misses its target; ingest has no run on main (#193) |

For each environment, retain commit, image digest, hardware/OS versions,
recording hashes, commands, timings, exit codes, logs with secrets removed,
failure drill outcomes and outstanding issue references. A missing record or
inconclusive test counts as **not ready**, never as a pass. Re-evaluate only
after blockers are resolved; do not silently waive a safety gate.

The `backup-restore-evidence` CI job applies the migrations, populates
PostgreSQL with a sealed recording and a suite whose version, finished run and
evaluated case results point at it, takes a custom-format logical backup using
the operator procedure, restores it into a fresh database, and compares three
SHA-256 hashes before and after restore: the recording archive, its projection
and `suite_hash`. `suite_hash` covers every column of the stored `suites`,
`suite_versions`, `suite_runs`, suite-run `jobs` and `case_results` rows,
timestamps included, as ordered rows with sorted keys. It proves stored suite
results survive restore. It does not re-execute the suite after restore, which
needs Docker and the runner image. The job publishes its pass/fail outcome,
the hashes and dump/restore timings as the `backup-restore-evidence` artifact.

After genuine results exist, record six entries (three agent identifiers in
each of two environment identifiers) with booleans for `capture`, `seal`,
`replay`, `comparison`, `ci_regression` and `isolation`, plus `recording_hash`
and `evidence_path`. Run `python scripts/verify_alpha_readiness.py results.json`
to reject missing or failed matrix entries. This validates inventory shape
only; it cannot authenticate evidence logs or supersede independent review.
