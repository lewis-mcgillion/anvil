"""The backup/restore evidence's suite hash against real PostgreSQL (ANVIL_TEST_DATABASE_URL).

Everything runs in one transaction that is rolled back, so the shared test
database keeps none of the evidence's fixed rows.
"""

import os

import pytest

from scripts import backup_restore_evidence as evidence_script

pytestmark = pytest.mark.skipif(not os.environ.get("ANVIL_TEST_DATABASE_URL"),
                                reason="ANVIL_TEST_DATABASE_URL not configured")


async def _seeded_then(mutation: str) -> tuple[dict, dict]:
    import asyncpg

    url = evidence_script.postgres_url(os.environ["ANVIL_TEST_DATABASE_URL"])
    events = evidence_script.fixture_events()
    manifest = evidence_script.recording_manifest(events)
    connection = await asyncpg.connect(url)
    try:
        transaction = connection.transaction()
        await transaction.start()
        try:
            await evidence_script.scope(connection)
            await evidence_script.populate(connection, events, manifest)
            baseline = await evidence_script.evidence(connection)
            await connection.execute(mutation, evidence_script.SUITE_RUN_ID)
            changed = await evidence_script.evidence(connection)
        finally:
            await transaction.rollback()
    finally:
        await connection.close()
    return baseline, changed


@pytest.mark.asyncio
async def test_seeded_suite_state_hashes_the_same_twice():
    baseline, again = await _seeded_then("SELECT $1::uuid")
    evidence_script.compare_evidence(baseline, again)
    assert len(baseline["suite_hash"]) == 64


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", [
    "UPDATE case_results SET status = 'pass', detail = NULL"
    " WHERE suite_run_id = $1 AND status = 'fail'",
    "DELETE FROM case_results WHERE suite_run_id = $1 AND position = 1",
])
async def test_a_changed_or_lost_case_result_fails_the_comparison(mutation):
    baseline, changed = await _seeded_then(mutation)
    assert changed["recording_archive_sha256"] == baseline["recording_archive_sha256"]
    with pytest.raises(AssertionError, match="suite_hash"):
        evidence_script.compare_evidence(baseline, changed)


FOREIGN_ORG_ID = "00000000-0000-7000-8000-0000000005ff"


class _Shared:
    """The test's connection, handed to the script; closing it is left to the test."""

    def __init__(self, connection):
        self._connection = connection

    def __getattr__(self, name):
        return getattr(self._connection, name)

    async def close(self):
        pass


@pytest.mark.asyncio
async def test_a_foreign_row_refuses_before_any_migration_or_insert(monkeypatch):
    import asyncpg

    url = evidence_script.postgres_url(os.environ["ANVIL_TEST_DATABASE_URL"])
    connection = await asyncpg.connect(url)
    touched = []

    async def migrate(*args):
        touched.append("migrate")

    async def in_scope(*args):
        touched.append("in_scope")

    def run(*args):
        touched.append("run")
        return 0.0

    async def connect(*args, **kwargs):
        return _Shared(connection)

    monkeypatch.setattr(evidence_script, "migrate", migrate)
    monkeypatch.setattr(evidence_script, "in_scope", in_scope)
    monkeypatch.setattr(evidence_script, "run", run)
    monkeypatch.setattr(asyncpg, "connect", connect)
    monkeypatch.setenv("ANVIL_SOURCE_DATABASE_URL", url)
    monkeypatch.setenv("ANVIL_RESTORE_DATABASE_URL", url.rsplit("/", 1)[0] + "/anvil_never_created")
    try:
        transaction = connection.transaction()
        await transaction.start()
        try:
            await connection.execute(
                "INSERT INTO organizations(id, slug, name) VALUES($1, 'operator-data', 'Operator')",
                FOREIGN_ORG_ID,
            )
            with pytest.raises(RuntimeError, match="not disposable.*organizations.id"):
                await evidence_script.main()
            assert touched == []
            assert await connection.fetchval(
                "SELECT count(*) FROM organizations WHERE id = $1", evidence_script.ORG_ID) == 0
        finally:
            await transaction.rollback()
    finally:
        await connection.close()
