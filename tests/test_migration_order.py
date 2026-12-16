from pathlib import Path

import pytest

from scripts.apply_migrations import MIGRATIONS, validate_migrations


ROOT = Path(__file__).parents[1]


def test_migration_order_matches_files_and_documentation():
    validate_migrations(ROOT)
    assert "0009_fault_reports" in MIGRATIONS


def test_unlisted_migration_is_rejected(tmp_path):
    (tmp_path / "migrations").mkdir()
    for migration in MIGRATIONS:
        (tmp_path / "migrations" / f"{migration}.sql").touch()
    (tmp_path / "migrations" / "0013_unlisted.sql").touch()
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "compatibility.md").write_text(
        "Apply migrations in order: "
        + ", ".join(f"`{migration}`" for migration in MIGRATIONS)
        + ".",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="unlisted=.*0013_unlisted"):
        validate_migrations(tmp_path)


def test_undocumented_migration_is_rejected(tmp_path):
    (tmp_path / "migrations").mkdir()
    for migration in MIGRATIONS:
        (tmp_path / "migrations" / f"{migration}.sql").touch()
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "compatibility.md").write_text(
        "Apply migrations in order: "
        + ", ".join(f"`{migration}`" for migration in MIGRATIONS if migration != "0009_fault_reports")
        + ".",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="documented migration order mismatch"):
        validate_migrations(tmp_path)


def test_artifact_run_scope_is_the_last_migration():
    assert MIGRATIONS[-1] == "0015_artifact_run_scope"
    sql = (ROOT / "migrations" / "0015_artifact_run_scope.sql").read_text(encoding="utf-8")
    assert "DROP CONSTRAINT artifacts_project_id_sha256_hash_key" in sql
    assert "UNIQUE (project_id, run_id, sha256_hash)" in sql


@pytest.mark.parametrize("migration", MIGRATIONS)
def test_every_migration_records_itself_before_commit(migration):
    sql = (ROOT / "migrations" / f"{migration}.sql").read_text(encoding="utf-8")
    record = f"INSERT INTO schema_migrations (version) VALUES ('{migration}');"
    assert sql.count(record) == 1, f"{migration} does not record itself in schema_migrations"
    assert sql.index(record) < sql.rindex("COMMIT;")
