import subprocess
import sys
from pathlib import Path

import pytest

from scripts.apply_migrations import MIGRATIONS, validate_migrations


ROOT = Path(__file__).parents[1]


def _compose_readme(migrations):
    names = " ".join(migrations)
    return (
        "Apply the migrations:\n\n```sh\n"
        f"for migration in {names}; do\n"
        '  psql -f "/anvil-migrations/${migration}.sql" || exit 1\n'
        "done\n```\n\nThe 0099_not_a_migration name after the loop is ignored; do not apply it.\n"
    )


def _tree(tmp_path, *, files=MIGRATIONS, documented=MIGRATIONS, compose=MIGRATIONS):
    (tmp_path / "migrations").mkdir()
    for migration in files:
        (tmp_path / "migrations" / f"{migration}.sql").touch()
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "compatibility.md").write_text(
        "Apply migrations in order: " + ", ".join(f"`{migration}`" for migration in documented) + ".",
        encoding="utf-8",
    )
    (tmp_path / "deploy" / "compose").mkdir(parents=True)
    (tmp_path / "deploy" / "compose" / "README.md").write_text(_compose_readme(compose), encoding="utf-8")
    return tmp_path


def test_migration_order_matches_files_and_documentation():
    validate_migrations(ROOT)
    assert "0009_fault_reports" in MIGRATIONS


def test_a_consistent_tree_is_accepted(tmp_path):
    validate_migrations(_tree(tmp_path))


def test_unlisted_migration_is_rejected(tmp_path):
    _tree(tmp_path, files=(*MIGRATIONS, "0013_unlisted"))

    with pytest.raises(ValueError, match="unlisted=.*0013_unlisted"):
        validate_migrations(tmp_path)


def test_undocumented_migration_is_rejected(tmp_path):
    _tree(tmp_path, documented=tuple(m for m in MIGRATIONS if m != "0009_fault_reports"))

    with pytest.raises(ValueError, match="documented migration order mismatch"):
        validate_migrations(tmp_path)


FAKE_PSQL = r'''#!{python}
"""Records applied migrations in $FAKE_PSQL_STATE, like schema_migrations."""
import json, os, sys
state_path = os.environ["FAKE_PSQL_STATE"]
state = json.load(open(state_path))
args = sys.argv[1:]
with open(state_path + ".calls", "a") as calls:
    calls.write(json.dumps(args) + "\n")
if "-c" in args and state.get("query_fail"):
    sys.stderr.write("psql: error: connection refused\n")
    sys.exit(2)
if "-c" in args:
    query = args[args.index("-c") + 1]
    if "to_regclass" in query:
        print("t" if state["table"] else "f")
    elif "SELECT version FROM schema_migrations" in query:
        print("\n".join(state["versions"]))
    else:
        sys.exit("unexpected query: " + query)
elif "-f" in args:
    path = args[args.index("-f") + 1]
    if not os.path.isfile(path):
        sys.exit(f"psql: error: {path}: No such file or directory")
    name = os.path.basename(path)[: -len(".sql")]
    print(f"psql ran {name}")
    if name in state.get("fail", ()):
        sys.stderr.write(f"psql:{name}.sql:1: ERROR: boom\n")
        sys.exit(3)
    state["table"] = True
    state["versions"].append(name)
    json.dump(state, open(state_path, "w"))
'''


def _run_script(tmp_path, versions, *, table=True, fail=(), query_fail=False, arguments=()):
    import json
    import os

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    psql = bin_dir / "psql"
    psql.write_text(FAKE_PSQL.replace("{python}", sys.executable), encoding="utf-8")
    psql.chmod(0o755)
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"table": table, "versions": list(versions), "fail": list(fail), "query_fail": query_fail}), encoding="utf-8")
    environment = {key: value for key, value in os.environ.items() if key != "PYTHONUNBUFFERED"}
    environment = {**environment, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "FAKE_PSQL_STATE": str(state)}
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "apply_migrations.py"), *arguments],
        capture_output=True, text=True, env=environment, cwd=tmp_path,
    )
    calls_path = tmp_path / "state.json.calls"
    calls = [json.loads(line) for line in calls_path.read_text().splitlines()] if calls_path.exists() else []
    return result, json.loads(state.read_text())["versions"], calls


def _applied_files(calls):
    return [call[call.index("-f") + 1] for call in calls if "-f" in call]


def test_fresh_database_applies_every_migration_in_order(tmp_path):
    result, versions, calls = _run_script(tmp_path, [], table=False)

    assert result.returncode == 0, result.stderr
    assert versions == list(MIGRATIONS)
    assert _applied_files(calls) == [f"migrations/{migration}.sql" for migration in MIGRATIONS]
    assert all(call[:2] == ["-v", "ON_ERROR_STOP=1"] for call in calls if "-f" in call)
    assert result.stdout.splitlines() == [
        line for migration in MIGRATIONS for line in (f"applying {migration}", f"psql ran {migration}")
    ]


def test_current_database_is_a_no_op(tmp_path):
    result, versions, calls = _run_script(tmp_path, MIGRATIONS)

    assert result.returncode == 0, result.stderr
    assert result.stdout == "nothing to apply: schema is current\n"
    assert versions == list(MIGRATIONS)
    assert _applied_files(calls) == []


def test_partly_migrated_database_applies_only_the_missing_migrations(tmp_path):
    result, versions, calls = _run_script(tmp_path, MIGRATIONS[:-1])

    assert result.returncode == 0, result.stderr
    assert _applied_files(calls) == [f"migrations/{MIGRATIONS[-1]}.sql"]
    assert versions == list(MIGRATIONS)
    assert result.stdout == f"applying {MIGRATIONS[-1]}\npsql ran {MIGRATIONS[-1]}\n"


def test_unknown_applied_version_fails_with_one_line(tmp_path):
    result, _, calls = _run_script(tmp_path, [*MIGRATIONS, "9999_from_the_future"])

    assert result.returncode == 1
    assert result.stderr == "schema_migrations has versions this checkout does not know: 9999_from_the_future\n"
    assert _applied_files(calls) == []


def test_a_gap_before_an_applied_migration_fails_with_one_line(tmp_path):
    applied = [migration for migration in MIGRATIONS if migration != "0009_fault_reports"]

    result, _, calls = _run_script(tmp_path, applied)

    assert result.returncode == 1
    assert result.stderr == (
        "schema_migrations is missing 0009_fault_reports, which precedes applied 0010_background_jobs\n"
    )
    assert _applied_files(calls) == []


def test_a_failing_migration_exits_one_without_a_traceback(tmp_path):
    result, versions, _ = _run_script(tmp_path, MIGRATIONS[:-2], fail=[MIGRATIONS[-1]])

    assert result.returncode == 1
    assert versions == list(MIGRATIONS[:-1])
    assert "Traceback" not in result.stderr
    assert result.stderr.splitlines()[-1] == f"migration {MIGRATIONS[-1]} failed (psql exit 3)"


def test_pending_migrations_rules():
    from scripts.apply_migrations import pending_migrations

    order = ("a", "b", "c")
    assert pending_migrations((), order) == order
    assert pending_migrations(("a",), order) == ("b", "c")
    assert pending_migrations(("b", "a", "c"), order) == ()
    with pytest.raises(ValueError, match=r"^schema_migrations has versions this checkout does not know: x, z$"):
        pending_migrations(("a", "z", "x"), order)
    with pytest.raises(ValueError, match=r"^schema_migrations is missing a, which precedes applied b$"):
        pending_migrations(("b",), order)


def test_unreachable_database_fails_with_one_line(tmp_path):
    result, _, calls = _run_script(tmp_path, [], query_fail=True)

    assert result.returncode == 1
    assert result.stderr == "cannot read schema_migrations (psql exit 2): psql: error: connection refused\n"
    assert _applied_files(calls) == []


def test_check_never_touches_the_database(tmp_path):
    result, _, calls = _run_script(tmp_path, [], arguments=["--check"])

    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert calls == []


def test_applied_versions_are_read_unaligned_and_tuples_only(tmp_path):
    _, _, calls = _run_script(tmp_path, MIGRATIONS)

    assert calls == [
        ["-v", "ON_ERROR_STOP=1", "-A", "-t", "-c", "SELECT to_regclass('public.schema_migrations') IS NOT NULL"],
        ["-v", "ON_ERROR_STOP=1", "-A", "-t", "-c", "SELECT version FROM schema_migrations"],
    ]


def test_artifact_run_scope_comes_right_before_project_rls():
    position = MIGRATIONS.index("0015_artifact_run_scope")
    assert MIGRATIONS[position - 1:position + 2] == (
        "0014_suites", "0015_artifact_run_scope", "0016_project_rls")
    sql = (ROOT / "migrations" / "0015_artifact_run_scope.sql").read_text(encoding="utf-8")
    assert "DROP CONSTRAINT artifacts_project_id_sha256_hash_key" in sql
    assert "UNIQUE (project_id, run_id, sha256_hash)" in sql


@pytest.mark.parametrize("migration", MIGRATIONS)
def test_every_migration_records_itself_before_commit(migration):
    sql = (ROOT / "migrations" / f"{migration}.sql").read_text(encoding="utf-8")
    record = f"INSERT INTO schema_migrations (version) VALUES ('{migration}');"
    assert sql.count(record) == 1, f"{migration} does not record itself in schema_migrations"
    assert sql.index(record) < sql.rindex("COMMIT;")


def test_the_server_requires_every_migration_in_order():
    from anvil_server.app import REQUIRED_MIGRATIONS

    assert REQUIRED_MIGRATIONS == MIGRATIONS


def test_compose_readme_missing_a_migration_is_rejected(tmp_path):
    compose = tuple(m for m in MIGRATIONS if m != "0014_suites")
    _tree(tmp_path, compose=compose)

    with pytest.raises(ValueError) as raised:
        validate_migrations(tmp_path)

    assert str(raised.value) == (
        f"deploy/compose/README.md migration order mismatch: expected={MIGRATIONS}, documented={compose}"
    )


def test_compose_readme_out_of_order_is_rejected(tmp_path):
    swapped = list(MIGRATIONS)
    swapped[1], swapped[2] = swapped[2], swapped[1]
    _tree(tmp_path, compose=tuple(swapped))

    with pytest.raises(ValueError, match="deploy/compose/README.md migration order mismatch"):
        validate_migrations(tmp_path)


def test_compose_readme_loop_may_span_continued_lines(tmp_path):
    _tree(tmp_path)
    names = " \\\n  ".join(MIGRATIONS)
    (tmp_path / "deploy" / "compose" / "README.md").write_text(
        f"```sh\nfor migration in {names}; do\n  true\ndone\n```\n", encoding="utf-8"
    )

    validate_migrations(tmp_path)


def test_compose_readme_without_a_migration_loop_is_rejected(tmp_path):
    _tree(tmp_path)
    (tmp_path / "deploy" / "compose" / "README.md").write_text("No loop here.\n", encoding="utf-8")

    with pytest.raises(ValueError, match=r"documented=\(\)"):
        validate_migrations(tmp_path)


def test_check_command_exits_one_and_names_the_compose_mismatch(tmp_path):
    readme = (ROOT / "deploy" / "compose" / "README.md").read_text(encoding="utf-8")
    assert " 0014_suites" in readme
    script = tmp_path / "scripts" / "apply_migrations.py"
    script.parent.mkdir()
    script.write_text((ROOT / "scripts" / "apply_migrations.py").read_text(encoding="utf-8"), encoding="utf-8")
    for path in ("migrations", "docs"):
        (tmp_path / path).symlink_to(ROOT / path)
    (tmp_path / "deploy" / "compose").mkdir(parents=True)
    (tmp_path / "deploy" / "compose" / "README.md").write_text(readme.replace(" 0014_suites", ""), encoding="utf-8")

    result = subprocess.run([sys.executable, str(script), "--check"], capture_output=True, text=True)

    assert result.returncode == 1
    assert "deploy/compose/README.md migration order mismatch" in result.stderr
    assert "0014_suites" in result.stderr


def test_check_command_accepts_the_repository():
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "apply_migrations.py"), "--check"], capture_output=True, text=True
    )

    assert (result.returncode, result.stderr) == (0, "")
