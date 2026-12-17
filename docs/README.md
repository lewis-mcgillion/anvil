# Anvil documentation

- [Architecture and technical plan](architecture.md) — the baseline contract:
  execution semantics, APIs, storage, security rules, testing and milestones.
- [What Anvil guarantees](guarantees.md) — every claim with the test that
  proves it, and an explicit list of what is not guaranteed.
- [Architecture decision records](adr/README.md) — binding decisions for
  execution modes, trust boundaries, storage, isolation, replay and the
  model broker.
- [Mandatory server-side capture policy](capture-policy.md) — what the server
  removes from every stored event, why it is not configurable, and what
  redaction costs a recording.
- [Audit trail, deletion and privacy](audit-and-deletion.md) — what is
  audited, what an audit row may contain, and what deleting a run destroys.
- [Hardening the HTTP surface](http-security.md) — the headers on every
  response, deny-by-default cross-origin access, and why CSRF is removed
  rather than mitigated.
- [Claude Code session recorder plugin](claude-code-plugin.md) — install the
  `anvil-recorder` plugin from a local marketplace, what it records (tool calls
  and file restore data), redaction, and capture gaps when Anvil is unreachable.
- [`claude plugin eval` regression cases](claude-plugin-eval.md) — `anvil export
  claude-eval`: a recorded session as a `claude plugin eval` case with fixed MCP
  mocks and a file restore scaffold, the command to run it in CI, exit codes,
  and what the case format cannot express.
- [Tutorial: from a failed Claude Code session to a regression case](tutorials/claude-code-regression.md)
  — record the corrected session, export it as a `claude plugin eval` case,
  commit it, and watch it fail on the broken plugin and pass on the fix, with a
  scripted stand-in model and no provider key.
- [Threat model](threat-model.md) — assets, adversaries, trust boundaries,
  threat scenarios (untrusted code, malicious recordings, secret leakage,
  tenant isolation) and operational rules for errors, cancellation and
  cleanup.

Documentation is validated in CI by `scripts/check_docs.py` (docs checks
workflow) and by `tests/test_guarantees.py`, which fails if a documented
guarantee cites a test that does not exist.
