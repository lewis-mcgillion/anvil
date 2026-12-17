"""Fail closed when required disposable-environment drill evidence is absent.

Every entry names the test that ran its drill. The test must call that drill's
injector from server/tests/failure_drills.py, so a test that never causes the
failure cannot stand in for the drill.
"""

import ast
import json
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
INJECTORS = {"database_outage": "stop_database", "disk_full": "fill_disk",
             "worker_crash": "kill_worker", "broker_outage": "refuse_provider",
             "high_load": "drive_capture_load", "cancellation": "cancel_runner"}
REQUIRED = frozenset(INJECTORS)


def _safe(path: object) -> bool:
    return (type(path) is str and bool(path) and not Path(path).is_absolute() and "\\" not in path
            and not any(part in ("", ".", "..") for part in path.split("/")))


def _calls(function: ast.AST) -> set[str]:
    names = set()
    for node in ast.walk(function):
        if isinstance(node, ast.Call):
            target = node.func
            names.add(target.id if isinstance(target, ast.Name) else getattr(target, "attr", ""))
    return names


def verify_test(drill: str, test: object, root: Path = ROOT) -> None:
    """Reject a drill whose named test does not exist or never calls the drill's injector."""
    path, _, name = test.partition("::") if type(test) is str else ("", "", "")
    if not _safe(path) or not path.endswith(".py") or not name.isidentifier():
        raise ValueError(f"{drill}: test must be 'path/to/test_file.py::test_name'")
    try:
        module = ast.parse((root / path).read_text())
    except (OSError, SyntaxError) as error:
        raise ValueError(f"{drill}: cannot read {path}") from error
    function = next((node for node in module.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                     and node.name == name), None)
    if function is None:
        raise ValueError(f"{drill}: {test} does not exist")
    if INJECTORS[drill] not in _calls(function):
        raise ValueError(f"{drill}: {test} does not exercise the failure; it never calls {INJECTORS[drill]}()")


def verify_record(record: object, root: Path = ROOT) -> None:
    if type(record) is not dict or record.get("drill") not in REQUIRED:
        raise ValueError("Unknown resilience drill")
    if (record.get("passed") is not True or type(record.get("revision")) is not str
            or not record["revision"] or type(record.get("platform")) is not str
            or not record["platform"] or type(record.get("orphan_runners")) is not int
            or record["orphan_runners"] != 0 or type(record.get("peak_memory_bytes")) is not int
            or record["peak_memory_bytes"] <= 0):
        raise ValueError(f"{record['drill']}: resilience drill lacks passing, bounded evidence")
    if not _safe(record.get("evidence_path")) or not record["evidence_path"].endswith(".json"):
        raise ValueError(f"{record['drill']}: resilience drill evidence path is unsafe")
    verify_test(record["drill"], record.get("test"), root)


def verify_drills(records: list[dict], root: Path = ROOT) -> None:
    if type(records) is not list:
        raise ValueError("Drill inventory must be a list")
    seen = []
    for record in records:
        verify_record(record, root)
        seen.append(record["drill"])
    if len(seen) != len(set(seen)):
        raise ValueError("Duplicate resilience drill")
    if missing := sorted(REQUIRED - set(seen)):
        raise ValueError(f"Missing resilience drills: {', '.join(missing)}")


if __name__ == "__main__":
    try:
        verify_drills(json.loads(Path(sys.argv[1]).read_text()))
    except (IndexError, OSError, ValueError) as error:
        print(f"Failure drills not verified: {error}", file=sys.stderr)
        raise SystemExit(1) from error
