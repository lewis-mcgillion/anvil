"""The evidence a drill records: written by `drill()` from what the run really did.

No PostgreSQL: these check the record itself, so a failing check cannot leave
a passed record behind and a record names the command and settings that
really produced it.
"""

import ast
import json
import shlex
import sys
from pathlib import Path

import pytest

import failure_drills
from failure_drills import drill

DRILL_TESTS = Path(__file__).resolve().parent / "test_postgres_failure_drills.py"


class Node:
    path = Path(__file__)
    originalname = "test_drill"


def recorded(directory: Path, name: str) -> dict:
    return json.loads((directory / f"{name}.json").read_text())


def test_drill_records_failed_when_a_check_inside_it_fails(tmp_path, monkeypatch):
    monkeypatch.setenv("ANVIL_DRILL_EVIDENCE_DIR", str(tmp_path))
    with pytest.raises(AssertionError):
        with drill("disk_full", Node()) as evidence:
            evidence["manifest"] = {"sha256_matches": False}
            assert evidence["manifest"]["sha256_matches"]
    record = recorded(tmp_path, "disk_full")
    assert record["passed"] is False
    assert record["observations"] == {"manifest": {"sha256_matches": False}}


def test_drill_records_passed_only_when_its_body_returns(tmp_path, monkeypatch):
    monkeypatch.setenv("ANVIL_DRILL_EVIDENCE_DIR", str(tmp_path))
    with drill("high_load", Node()) as evidence:
        evidence["checked"] = True
    assert recorded(tmp_path, "high_load")["passed"] is True


def test_recorded_command_is_the_pytest_invocation_not_operator_text(tmp_path, monkeypatch):
    monkeypatch.setenv("ANVIL_DRILL_EVIDENCE_DIR", str(tmp_path))
    monkeypatch.setenv("ANVIL_DRILL_COMMAND", "anything the operator typed")
    main = str(Path(pytest.__file__).parent / "__main__.py")
    monkeypatch.setattr(sys, "argv", [main, "-q", "server/tests/test_x.py::test_y"])
    with drill("high_load", Node()):
        pass
    command = recorded(tmp_path, "high_load")["environment"]["command"]
    assert command == shlex.join([sys.executable, "-m", "pytest", "-q", "server/tests/test_x.py::test_y"])


def test_record_holds_drill_settings_without_passwords(tmp_path, monkeypatch):
    monkeypatch.setenv("ANVIL_DRILL_EVIDENCE_DIR", str(tmp_path))
    monkeypatch.setenv("ANVIL_DRILL_DATABASE_STOP", "pg_ctl -D /data stop -m fast")
    monkeypatch.setenv("ANVIL_DRILL_DATABASE_START", "pg_ctl -D /data start")
    monkeypatch.setenv("ANVIL_TEST_DATABASE_URL", "postgresql+asyncpg://runtime:hunter2@localhost:5433/postgres")
    with drill("database_outage", Node()):
        pass
    record = json.dumps(recorded(tmp_path, "database_outage"))
    settings = recorded(tmp_path, "database_outage")["environment"]["settings"]
    assert settings["ANVIL_DRILL_DATABASE_STOP"] == "pg_ctl -D /data stop -m fast"
    assert settings["ANVIL_DRILL_DATABASE_START"] == "pg_ctl -D /data start"
    assert settings["ANVIL_TEST_DATABASE_URL"] == "postgresql+asyncpg://runtime:***@localhost:5433/postgres"
    assert "hunter2" not in record


@pytest.mark.parametrize("name,value,secret", [
    ("ANVIL_TEST_DATABASE_URL", "postgresql+asyncpg://u@h/db?password=s3cretQ", "s3cretQ"),
    ("ANVIL_TEST_DATABASE_URL", "postgresql+asyncpg://u@h/db?sslmode=disable&password=s3cretQ&x=1", "s3cretQ"),
    ("ANVIL_DRILL_DATABASE_STOP", "PGPASSWORD=s3cretP pg_ctl -D /data stop", "s3cretP"),
    ("ANVIL_DRILL_DATABASE_STOP", "env PGPASSWORD='s3 cretP' psql -c 'select 1'", "cretP"),
    ("ANVIL_DRILL_ADMIN_DATABASE_URL", "host=localhost port=5433 user=postgres password=s3cretD dbname=postgres", "s3cretD"),
    ("ANVIL_DRILL_DATABASE_START", "curl http://admin:s3cretC@localhost:9/start", "s3cretC"),
    ("ANVIL_DRILL_DATABASE_START", "psql postgresql://postgres:s3cretS@localhost/postgres -c 'select 1'", "s3cretS"),
])
def test_record_masks_every_password_form(tmp_path, monkeypatch, name, value, secret):
    monkeypatch.setenv("ANVIL_DRILL_EVIDENCE_DIR", str(tmp_path))
    monkeypatch.setenv(name, value)
    with drill("database_outage", Node()):
        pass
    record = recorded(tmp_path, "database_outage")
    assert secret not in json.dumps(record)
    assert "***" in record["environment"]["settings"][name]


@pytest.mark.parametrize("name,value,expected", [
    ("ANVIL_TEST_DATABASE_URL", "postgres://u:p@ss@h/db", "postgres://u:***@h/db"),
    ("ANVIL_TEST_DATABASE_URL", "redis://:My@Secret#Pass@cache:6379", "redis://:***@cache:6379"),
    ("ANVIL_TEST_DATABASE_URL", "postgresql+asyncpg://u:Zx9+/Kq2w==@db:5432/anvil",
     "postgresql+asyncpg://u:***@db:5432/anvil"),
    ("ANVIL_TEST_DATABASE_URL", "postgres://u:ab/c@d@h/db", "postgres://u:***@h/db"),
    ("ANVIL_TEST_DATABASE_URL", "postgresql://u:pw@db/anvil?sslmode=verify-full&sslpassword=k3y@Passphrase",
     "postgresql://u:***@db/anvil?sslmode=verify-full&sslpassword=***"),
    ("ANVIL_TEST_DATABASE_URL", "postgres://u:pw@db:5432/anvil;PGPASSWORD=n3w@Pass",
     "postgres://u:***@db:5432/anvil;PGPASSWORD=***"),
    ("ANVIL_DRILL_DATABASE_START", "psql postgresql://postgres:s3@cretS@localhost/postgres -c 'select 1'",
     "psql postgresql://postgres:***@localhost/postgres -c 'select 1'"),
], ids=["at-sign", "empty-user", "slash-in-password", "slash-and-at-in-password", "query-keyword-after-userinfo",
    "assignment-after-userinfo", "command"])
def test_a_url_password_is_masked_to_the_last_at_sign_before_the_host(tmp_path, monkeypatch, name, value,
                                                                     expected):
    monkeypatch.setenv("ANVIL_DRILL_EVIDENCE_DIR", str(tmp_path))
    monkeypatch.setenv(name, value)
    with drill("database_outage", Node()):
        pass
    assert recorded(tmp_path, "database_outage")["environment"]["settings"][name] == expected


def test_settings_that_are_not_urls_never_break_the_record(tmp_path, monkeypatch):
    monkeypatch.setenv("ANVIL_DRILL_EVIDENCE_DIR", str(tmp_path))
    monkeypatch.setenv("ANVIL_DRILL_DATABASE_STOP", "sh -c 'echo :// && pg_ctl stop'")
    with pytest.raises(AssertionError, match="real outcome"):
        with drill("database_outage", Node()):
            raise AssertionError("real outcome")
    assert recorded(tmp_path, "database_outage")["passed"] is False


@pytest.mark.parametrize("stop,start", [("stop", None), (None, "start"), (None, None), ("stop", "")])
def test_outage_drill_needs_both_stop_and_start_commands(monkeypatch, stop, start):
    for name, value in (("ANVIL_DRILL_DATABASE_STOP", stop), ("ANVIL_DRILL_DATABASE_START", start)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    assert failure_drills.database_commands() is None


def test_outage_drill_commands_when_both_are_set(monkeypatch):
    monkeypatch.setenv("ANVIL_DRILL_DATABASE_STOP", "stop")
    monkeypatch.setenv("ANVIL_DRILL_DATABASE_START", "start")
    assert failure_drills.database_commands() == ("stop", "start")


def test_drill_checks_run_inside_the_drill_they_record():
    """An assert after `with drill(...)` runs after the passed record is written."""
    module = ast.parse(DRILL_TESTS.read_text())
    late = []
    for function in module.body:
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for statement in ast.walk(function):
            if not isinstance(statement, (ast.With, ast.AsyncWith)) or not any(
                    isinstance(item.context_expr, ast.Call)
                    and getattr(item.context_expr.func, "id", None) == "drill" for item in statement.items):
                continue
            body = next(block for block in _blocks(function) if statement in block)
            for after in body[body.index(statement) + 1:]:
                late += [f"{function.name}:{node.lineno}" for node in ast.walk(after)
                         if isinstance(node, ast.Assert)]
    assert late == []


def _blocks(function):
    for node in ast.walk(function):
        for field in ("body", "orelse", "finalbody"):
            block = getattr(node, field, None)
            if isinstance(block, list):
                yield block
