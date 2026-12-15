"""Suite runs without a database: what can run, case verdicts and the CLI gate."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from anvil_server.cli import main
from anvil_server.suite_runs import SuiteRejected, case_budgets, evaluate_case, parse_runnable
from anvil_server.suites import SuiteError

IMAGE = "localhost/anvil/runner@sha256:" + "d" * 64
MANIFEST = "a" * 64
ASSERTIONS = [
    {"kind": "outcome", "expected": "succeeded"},
    {"kind": "fixtures.unmatched", "expected": 0},
    {"kind": "budget", "target": "max_model_calls", "expected": 2},
    {"kind": "budget", "target": "max_tool_calls", "expected": 1},
]


def suite_yaml(manifest_hash=MANIFEST, image=IMAGE, name="inventory-gate", case=""):
    """The example agent's suite: it must finish, consume every fixture and stay in budget."""
    return f"""apiVersion: anvil.dev/v1alpha1
kind: RegressionSuite
name: {name}
cases:
  - id: inventory-lookup
    recording:
      file: recordings/inventory.anvil
      sha256: {manifest_hash}
    agent:
      image: {image}
      entrypoint: example_agent:run
      adapter: anvil-example
      adapter_version: 1.0.0
    seed: 0
    budgets:
      max_wall_time_seconds: 60
{case}    assertions:
      - kind: outcome
        expected: succeeded
      - kind: fixtures.unmatched
        expected: 0
      - kind: budget
        target: max_model_calls
        expected: 2
      - kind: budget
        target: max_tool_calls
        expected: 1
"""


def attempt(outcome="succeeded", failure=None, resources=None):
    if resources is None and outcome == "succeeded":
        resources = {"model_calls": 2, "tool_calls": 1, "input_tokens": 40,
                     "output_tokens": 10, "spend_micro_usd": 0}
    return {"outcome": outcome, "failure_code": failure, "duration_ms": 900,
            "resources": resources, "provenance": {}, "sha256": "0" * 64}


def test_a_runnable_suite_maps_its_budgets_to_the_runner():
    suite = parse_runnable(suite_yaml())
    budgets = case_budgets(suite.cases[0])
    assert (budgets.wall_time_seconds, budgets.max_model_calls, budgets.max_spend_micro_usd) == \
        (60, 20, 1_000_000)


@pytest.mark.parametrize("case", [
    "    initial_state:\n      step: 1\n",
    "    fault_plan:\n      file: plans/timeout.json\n      sha256: " + "b" * 64 + "\n",
])
def test_cases_the_recorded_runner_cannot_honour_are_rejected(case):
    with pytest.raises(SuiteRejected, match="inventory-lookup"):
        parse_runnable(suite_yaml(case=case))


def test_agents_the_registry_cannot_hold_are_rejected():
    with pytest.raises(SuiteRejected, match="without a port"):
        parse_runnable(suite_yaml(image="registry.local:5000/runner@sha256:" + "d" * 64))
    with pytest.raises(SuiteRejected, match="budgets"):
        parse_runnable(suite_yaml().replace("max_wall_time_seconds: 60",
                                            "max_wall_time_seconds: 99999999999"))
    with pytest.raises(SuiteError):
        parse_runnable(suite_yaml().replace("seed: 0", "seed: 0\n    unknown: true"))


def test_a_replay_within_budget_passes():
    assert evaluate_case(ASSERTIONS, "succeeded", None, attempt()) == ("pass", None)


def test_a_strict_fixture_mismatch_is_a_regression():
    status, detail = evaluate_case(ASSERTIONS, "failed", None,
                                   attempt("failed", "fixture_mismatch"))
    assert status == "fail"
    assert detail.startswith("attempt failed: fixture_mismatch; outcome: fail (mismatch)")
    # Budgets the failed attempt never reported stay unknown rather than passing.
    assert "budget[max_model_calls]: inconclusive" in detail


def test_a_budget_overrun_fails_the_budget_assertion():
    over = {"model_calls": 3, "tool_calls": 1, "input_tokens": 60, "output_tokens": 15,
            "spend_micro_usd": 0}
    status, detail = evaluate_case(ASSERTIONS, "failed", None,
                                   attempt("failed", "resource_budget_exceeded", over))
    assert status == "fail"
    assert "budget[max_model_calls]: fail (mismatch)" in detail
    assert "budget[max_tool_calls]" not in detail


@pytest.mark.parametrize("outcome,failure", [("failed", "runner_error"), ("timed_out", None),
                                             ("failed", "incomplete_resource_accounting")])
def test_infrastructure_failures_are_errors_not_regressions(outcome, failure):
    status, detail = evaluate_case(ASSERTIONS, "failed", None, attempt(outcome, failure))
    assert (status, detail) == ("error", f"attempt {outcome}: {failure}")


def test_cancelled_and_missing_attempts():
    assert evaluate_case(ASSERTIONS, "cancelled", None, None) == ("cancelled", None)
    assert evaluate_case(ASSERTIONS, "cancelled", None, attempt("cancelled")) == ("cancelled", None)
    assert evaluate_case(ASSERTIONS, "failed", "recording cannot be replayed", None) == \
        ("error", "recording cannot be replayed")


def test_evidence_a_replay_does_not_produce_is_inconclusive():
    status, detail = evaluate_case([{"kind": "output.contains", "expected": "in stock"}],
                                   "succeeded", None, attempt())
    assert (status, detail) == ("inconclusive",
                                "output.contains: inconclusive (Output evidence unavailable)")


class FakeServer:
    """Answers the five calls `anvil test run` makes with a scripted suite run."""

    def __init__(self, cases, version_status=201, run_status="succeeded"):
        self.cases, self.version_status, self.run_status = cases, version_status, run_status
        self.requests = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, status, body, content_type="application/json", headers=()):
                data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                for name, value in headers:
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                length = int(self.headers["Content-Length"])
                fake.requests.append((self.path, self.headers.get("Idempotency-Key"),
                                      json.loads(self.rfile.read(length))))
                if self.path == "/v1/projects/p1/suites":
                    self.reply(201, {"id": "s1"})
                elif self.path == "/v1/projects/p1/suites/s1/versions":
                    if fake.version_status != 201:
                        self.reply(fake.version_status, {"detail": "Case inventory-lookup: no recording"},
                                   "application/problem+json")
                    else:
                        self.reply(201, {"id": "v1"})
                else:
                    self.reply(202, {"job_id": "j1", "job_url": "/v1/projects/p1/jobs/j1",
                                     "status": "queued"},
                               headers=[("Location", "/v1/projects/p1/suite-runs/r1")])

            def do_GET(self):
                fake.requests.append((self.path, None, None))
                if self.path == "/v1/projects/p1/suite-runs/r1/report?format=markdown":
                    self.reply(200, "| Case | Status |\n", "text/markdown")
                    return
                polls = sum(path == "/v1/projects/p1/suite-runs/r1" for path, _, _ in fake.requests)
                done = polls > 1
                self.reply(200, {"id": "r1", "status": fake.run_status if done else "running",
                                 "cases": fake.cases if done else []})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def suite_file(tmp_path):
    path = tmp_path / "suite.yaml"
    path.write_text(suite_yaml())
    return path


def run(suite_file, url, *extra):
    return main(["test", "run", str(suite_file), "--api", url, "--project", "p1",
                 "--poll-interval", "0.05", "--token", "t", *extra])


@pytest.mark.parametrize("statuses,code", [
    (["pass"], 0), (["pass", "fail"], 1), (["fail", "error"], 3), (["inconclusive"], 5),
])
def test_the_cli_exits_with_the_suite_gate(suite_file, capsys, statuses, code):
    cases = [{"name": f"case-{index}", "status": status} for index, status in enumerate(statuses)]
    with FakeServer(cases) as server:
        assert run(suite_file, server.url) == code
    output = capsys.readouterr()
    assert output.out == "| Case | Status |\n"
    assert output.err.splitlines()[-1].startswith("suite inventory-gate: ")


def test_reruns_reuse_the_suite_and_version_but_start_a_new_run(suite_file):
    with FakeServer([{"name": "c", "status": "pass"}]) as server:
        assert run(suite_file, server.url) == 0
        assert run(suite_file, server.url) == 0
    keys = [(path, key) for path, key, body in server.requests if key is not None]
    assert keys[0] == keys[3] and keys[1] == keys[4]
    assert keys[2] != keys[5]
    assert server.requests[1][2] == {"yaml": suite_file.read_text()}


def test_a_cancelled_run_exits_4(suite_file):
    with FakeServer([], run_status="cancelled") as server:
        assert run(suite_file, server.url) == 4


def test_a_suite_the_server_rejects_is_invalid_input(suite_file, capsys):
    with FakeServer([], version_status=409) as server:
        assert run(suite_file, server.url) == 2
    assert "no recording" in capsys.readouterr().err


def test_invalid_input_and_unreachable_servers(suite_file, tmp_path):
    broken = tmp_path / "broken.yaml"
    broken.write_text(suite_yaml().replace("seed: 0", "seed: -1"))
    with FakeServer([]) as server:
        assert run(broken, server.url) == 2
        assert server.requests == []
        assert main(["test", "run", str(suite_file), "--api", server.url]) == 2
        assert main(["test", "run", str(suite_file), "--unknown"]) == 2
    with FakeServer([]) as server:
        url = server.url
    assert run(suite_file, url) == 3
