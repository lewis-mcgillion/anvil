# Offline suite and fault testing cookbook

These examples use immutable recorded fixtures. They cannot trigger
production model or tool execution.

## Check the offline compiler, assertions and fault engine

From a clean Python 3.12 virtual environment with `server[test]` installed,
run:

```sh
PYTHONPATH=server python -m pytest -q server/tests/test_suites.py \
  server/tests/test_suite_assertions.py server/tests/test_fault_engine.py \
  server/tests/test_replay_fixtures.py
```

The group has 266 tests. They need the declared server test dependencies,
including `rfc8785`, in the same environment. They run no agent code.

Scenarios exercised by these tests:

- Changed model prompt or tool arguments: strict fixture mismatch aborts
  rather than falling back to a provider.
- Missing or duplicate fixture: result is explicit error/inconclusive, never
  a passing assertion.
- Simulated tool timeout: injected logical delay and failure are recorded
  without waiting or contacting original tools.
- Truncated stream and prompt injection: unsafe content remains input data;
  payload mutation is bounded and replay-ineligible where appropriate.
- Judge uncertainty: optional semantic judgment must never replace the
  deterministic comparison verdict.

`docs/suites.md` defines the YAML schema, source paths, strict selectors
and supported assertions. `docs/faults.md` defines typed fault plans and
evidence. Cancellation and exceptions leave an explicit terminal outcome;
fixture sessions must be closed and discarded, never reused to claim a pass.
`fixtures/suites/recording.json` is an opaque checksum fixture, not a sealed
recording, so a passing parser test says nothing about replay.

## Gate CI on a suite run against the server

`anvil test run` sends a suite to the server, waits for the run and exits
with its gate. Each case re-executes its agent image against a sealed
recording in the isolated runner, with every model and tool call served from
the recording. See [Recorded re-execution](../recorded-reexecution.md) for
what the runner needs.

1. Capture and seal a run of your agent. Read its recording with
   `GET /v1/projects/{project_id}/recordings/{recording_id}` and copy
   `manifest_hash` without the `sha256:` prefix.
2. Write a suite whose case names that hash as `recording.sha256` and pins
   the agent image by digest. The server resolves the hash to the recording
   and never reads `recording.file`, so `file` can name where you keep an
   archive of it.

   ```yaml
   apiVersion: anvil.dev/v1alpha1
   kind: RegressionSuite
   name: inventory-gate
   cases:
     - id: inventory-lookup
       recording:
         file: recordings/inventory.anvil
         sha256: <manifest hash>
       agent:
         image: registry.example/agent@sha256:<image digest>
         entrypoint: example_agent:run
         adapter: anvil-example
         adapter_version: 1.0.0
       seed: 0
       assertions:
         - kind: outcome
           expected: succeeded
         - kind: fixtures.unmatched
           expected: 0
         - kind: budget
           target: max_model_calls
           expected: 2
   ```

3. Run the suite with a key that has `suites:write` and `suites:read`, and
   run a worker (`python -m anvil_server.worker`) for the project:

   ```sh
   ANVIL_TOKEN=... anvil test run suite.yaml --api https://anvil.example \
     --project <project id> --format junit --report suite.xml
   ```

The command creates the suite and a version the first time and reuses them
on a rerun of the same file. It starts a new run every time. The report goes
to `--report`, or to stdout, in `json`, `junit` or `markdown`. Each case's
status and detail go to stderr.

| Exit | Gate |
|---|---|
| 0 | Every case passed |
| 1 | A case failed: a regression |
| 2 | The suite or the command line is invalid, or a case's recording is missing |
| 3 | Infrastructure or API error, or the run did not finish within `--wait` |
| 4 | The run or a case was cancelled |
| 5 | A case was inconclusive |

A case passes only on evidence the supervisor recorded. A changed prompt,
changed tool arguments, an extra call or a skipped call stops the attempt
with `failure_code: fixture_mismatch`, so `outcome: succeeded` fails. A
budget overrun fails the matching `budget` assertion. A timeout or runner
error is `error`, not a regression. The runner does not yet return the
agent's output or tool calls, so `output.*`, `tool.*` and `model.request`
assertions are `inconclusive`. Cases with a fault plan or initial state are
rejected with `400`.

The `suite-gate` job in `.github/workflows/runner-isolation.yml` proves the
gate with no secrets. It builds the runner image and a copy whose example
agent has a changed system prompt, then runs `server/tests/test_suite_e2e.py`.
The baseline suite exits 0 and the regressed image exits 1.
`server/tests/test_postgres_suites.py` covers the same flow in the
`postgres` CI job without a container runtime.
