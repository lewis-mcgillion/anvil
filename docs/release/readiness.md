# Alpha/beta readiness evidence gate

Status: **not ready**. Never sign or publish a release based only on this
checklist. Evidence must come from executed tests on two independent,
documented self-hosted environments and three synthetic agent workloads.

| Gate | Required proof | Current state |
|---|---|---|
| Synthetic agents | Three different agents capture, seal, replay and compare | Not met. No three-agent matrix has been run or recorded, so there is no `results.json` for `scripts/verify_alpha_readiness.py` |
| Self-hosted installs | Fresh startup in two environments with recorded artifacts | One of two: the `fresh-install` CI job on a GitHub-hosted runner ([evidence](install/fresh-install-github-actions.json)). No second, independent environment is recorded |
| CI regression path | Baseline passes and deliberate regression fails without secrets | Not met. Suites do not yet run against the server (#190) |
| Isolation | Production network/tool side effects denied under adversarial probes | Real-container isolation tests run in the `Runner isolation` workflow; no alpha matrix entry records them |
| Security/operability | TLS/OIDC, backup/restore, budgets and incident tests pass | Backup/restore evidence runs in CI. Three of six failure drills pass with recorded evidence; disk full, broker outage and cancellation have never run ([failure-drills.md](../failure-drills.md)). Benchmarks are recorded and four of five targets are unmet ([architecture.md](../architecture.md#testing-and-quality-gates)) |
| Artifact provenance | Signed artifacts, SBOM and verification | Not met. No workflow builds release packages or images, so there is nothing to sign or describe with an SBOM. Attesting pull-request builds would sign artifacts nobody ships |

For each environment, retain commit, image digest, hardware/OS versions,
recording hashes, commands, timings, exit codes, logs with secrets removed,
failure drill outcomes and outstanding issue references. A missing record or
inconclusive test counts as **not ready**, never as a pass. Re-evaluate only
after blockers are resolved; do not silently waive a safety gate.

## Fresh install

`scripts/fresh_install_evidence.py` installs the Compose deployment from
nothing by following `deploy/compose/README.md`: it starts PostgreSQL, runs the
README's shell block (migrations, runtime role, API), starts the dashboard, and
waits for `GET /health/ready` and the dashboard page. It records each step's
command, exit status and duration, the Docker and host versions, the
containers and image IDs and the last log lines, then removes the deployment
and its volume. The `fresh-install` job in
`.github/workflows/benchmarks-and-install.yml` runs it on every push.

INSTALL_OUTCOME

The second environment is unmet. The machine this evidence was prepared on has
no container runtime, so no second install was run, and none is recorded here.
Record it by running the script on another host:

```sh
python scripts/fresh_install_evidence.py --environment NAME \
  --output docs/release/install/fresh-install-NAME.json
```

## Backup and restore

The `backup-restore-evidence` CI job populates PostgreSQL, takes a custom-format
logical backup using the operator procedure, restores it into a fresh database,
and compares the recording archive and projection SHA-256 hashes before and
after restore. Suite re-run hashes are not asserted until #190 provides the
recorded suites. The job publishes its pass/fail outcome and dump/restore
timings as the `backup-restore-evidence` artifact.

## Alpha matrix

After genuine results exist, record six entries (three agent identifiers in
each of two environment identifiers) with booleans for `capture`, `seal`,
`replay`, `comparison`, `ci_regression` and `isolation`, plus `recording_hash`
and `evidence_path`. Run `python scripts/verify_alpha_readiness.py results.json`
to reject missing or failed matrix entries. This validates inventory shape
only; it cannot authenticate evidence logs or supersede independent review.
