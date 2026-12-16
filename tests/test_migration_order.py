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
