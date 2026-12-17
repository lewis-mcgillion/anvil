import json
import tempfile
import unittest
from pathlib import Path

from scripts.verify_failure_drills import INJECTORS, REQUIRED, ROOT, verify_drills

INVENTORY = ROOT / "docs/release/failure-drills.json"


def drill_tests(directory: Path) -> None:
    lines = []
    for drill, injector in INJECTORS.items():
        lines += [f"async def test_{drill}():", "    with drill():", f"        await {injector}(process)", ""]
    lines += ["def test_unrelated():", "    assert True", ""]
    (directory / "test_drills.py").write_text("\n".join(lines))


def records(test=lambda drill: f"test_drills.py::test_{drill}"):
    return [{"drill": drill, "test": test(drill), "passed": True, "revision": "abc123",
             "platform": "linux", "evidence_path": f"logs/{drill}.json", "orphan_runners": 0,
             "peak_memory_bytes": 1024} for drill in sorted(REQUIRED)]


class FailureDrillTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        drill_tests(self.root)

    def test_all_required_drills_need_passing_evidence(self):
        verify_drills(records(), self.root)

    def test_missing_failure_and_unbounded_resource_evidence_rejected(self):
        for mutation in (lambda values: values.pop(),
                         lambda values: values.append(dict(values[0])),
                         lambda values: values[0].update(passed=False),
                         lambda values: values[0].update(orphan_runners=1),
                         lambda values: values[0].update(peak_memory_bytes=0),
                         lambda values: values[0].update(evidence_path=""),
                         lambda values: values[0].update(evidence_path="../secrets.json"),
                         lambda values: values[0].update(evidence_path="/etc/passwd.json"),
                         lambda values: values[0].update(evidence_path="logs\\file.json")):
            values = records()
            mutation(values)
            with self.assertRaises(ValueError):
                verify_drills(values, self.root)

    def test_rejection_names_the_drill_that_failed_or_is_unbounded(self):
        for change in ({"passed": False}, {"orphan_runners": 1}, {"peak_memory_bytes": 0}):
            values = records()
            cancellation = next(value for value in values if value["drill"] == "cancellation")
            cancellation.update(change)
            with self.assertRaises(ValueError) as raised:
                verify_drills(values, self.root)
            self.assertTrue(str(raised.exception).startswith("cancellation: "), raised.exception)

    def test_drill_naming_a_test_that_never_injects_the_failure_is_rejected(self):
        for test in ("test_drills.py::test_unrelated",
                     "test_drills.py::test_worker_crash",
                     "test_drills.py::test_missing",
                     "missing.py::test_database_outage",
                     "../test_drills.py::test_database_outage",
                     "test_drills.py"):
            values = records()
            database_outage = next(value for value in values if value["drill"] == "database_outage")
            database_outage["test"] = test
            with self.assertRaises(ValueError) as raised:
                verify_drills(values, self.root)
            self.assertIn("database_outage", str(raised.exception))

    def test_recorded_drills_name_tests_that_inject_their_failure(self):
        recorded = json.loads(INVENTORY.read_text())
        for record in recorded:
            evidence = json.loads((ROOT / record["evidence_path"]).read_text())
            self.assertEqual(evidence, record)
        missing = sorted(REQUIRED - {record["drill"] for record in recorded})
        failed = [record["drill"] for record in recorded if record["passed"] is not True]
        if not missing and not failed:
            verify_drills(recorded)
            return
        # An incomplete or failing inventory is recorded as it is; the verifier
        # must reject it, naming the first failed drill or the missing ones.
        with self.assertRaises(ValueError) as raised:
            verify_drills(recorded)
        expected = (f"{failed[0]}: " if failed else f"Missing resilience drills: {', '.join(missing)}")
        self.assertTrue(str(raised.exception).startswith(expected), raised.exception)
