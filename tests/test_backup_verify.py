from pathlib import Path
import tempfile
import unittest

from scripts.backup_verify import recording_hashes, verify_restore
from scripts.backup_restore_evidence import (ORG_ID, PROJECT_ID, compare_evidence,
                                             database_name, disposable_refusal, postgres_url,
                                             restore_server_refusal, suite_hash)


class BackupVerifyTests(unittest.TestCase):
    def test_backup_evidence_accepts_sqlalchemy_and_libpq_urls(self):
        sqlalchemy_url = "postgresql+asyncpg" + "://localhost/db"
        libpq_url = "postgres" + "ql://localhost/db"
        self.assertEqual(
            postgres_url(sqlalchemy_url),
            libpq_url,
        )
        self.assertEqual(
            database_name(libpq_url),
            "db",
        )

    def test_suite_hash_is_canonical_and_covers_every_row(self):
        state = {"case_results": [{"case_id": "a", "status": "pass", "position": 0},
                                  {"case_id": "b", "status": "fail", "position": 1}],
                 "suites": [{"id": "s", "created_at": "2026-01-01T00:00:00+00:00"}]}
        reordered_keys = {"suites": [{"created_at": "2026-01-01T00:00:00+00:00", "id": "s"}],
                          "case_results": [{"position": 0, "status": "pass", "case_id": "a"},
                                           {"position": 1, "status": "fail", "case_id": "b"}]}
        self.assertEqual(suite_hash(state), suite_hash(reordered_keys))
        changed = {**state, "case_results": [state["case_results"][0],
                                             {**state["case_results"][1], "status": "pass"}]}
        lost = {**state, "case_results": state["case_results"][:1]}
        retimed = {**state, "suites": [{"id": "s", "created_at": "2026-01-02T00:00:00+00:00"}]}
        for other in (changed, lost, retimed):
            self.assertNotEqual(suite_hash(state), suite_hash(other))

    def test_restored_evidence_must_match_every_hash(self):
        baseline = {"recording_archive_sha256": "a" * 64, "projection_hash": "b" * 64,
                    "suite_hash": "c" * 64}
        compare_evidence(baseline, dict(baseline))
        with self.assertRaisesRegex(AssertionError, "suite_hash"):
            compare_evidence(baseline, {**baseline, "suite_hash": "d" * 64})

    def test_only_a_database_without_foreign_rows_is_disposable(self):
        self.assertIsNone(disposable_refusal({}, [], "source"))
        self.assertIsNone(disposable_refusal({"runs": [], "organizations": []}, [], "source"))
        refusal = disposable_refusal({"runs": ["project_id"], "organizations": ["id"],
                                      "suites": []}, [], "source")
        self.assertIn("not disposable", refusal)
        self.assertIn("organizations.id", refusal)
        self.assertIn("runs.project_id", refusal)
        self.assertNotIn("suites", refusal)
        self.assertIn(PROJECT_ID, refusal)
        self.assertIn(ORG_ID, refusal)

    def test_rows_hidden_by_row_level_security_make_the_database_unverifiable(self):
        refusal = disposable_refusal({"runs": []}, ["runs"], "source")
        self.assertIn("row-level security", refusal)
        self.assertIn("runs", refusal)

    def test_the_refusal_names_the_database_and_its_variable(self):
        refusal = disposable_refusal({"organizations": ["id"]}, [], "restore")
        self.assertIn("restore database is not disposable", refusal)
        self.assertIn("ANVIL_RESTORE_DATABASE_URL", refusal)

    def test_a_restore_database_on_another_server_is_refused(self):
        scheme = "postgres" + "ql://"
        source = scheme + "postgres@db-a:5432/postgres"
        self.assertIsNone(restore_server_refusal(source, scheme + "postgres@db-a:5432/anvil_restore"))
        self.assertIsNone(restore_server_refusal(
            "postgresql+asyncpg" + "://postgres@db-a:5432/postgres",
            scheme + "other@DB-A:5432/anvil_restore"))
        for restore in (scheme + "postgres@db-b:5432/anvil_restore",
                        scheme + "postgres@db-a:5433/anvil_restore",
                        scheme + "postgres@db-a/anvil_restore"):
            refusal = restore_server_refusal(source, restore)
            self.assertIn("ANVIL_RESTORE_DATABASE_URL", refusal)
            self.assertIn("ANVIL_SOURCE_DATABASE_URL", refusal)
        socket = scheme + "/postgres?host=/run/a"
        self.assertIsNone(restore_server_refusal(socket, scheme + "/anvil_restore?host=/run/a"))
        self.assertIsNotNone(restore_server_refusal(socket, scheme + "/anvil_restore?host=/run/b"))

    def test_restored_archive_hashes_match_byte_for_byte(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "recording.anvil"
            archive.write_bytes(b"recorded evidence")
            expected = recording_hashes([archive])
            verify_restore(expected, [archive])
            archive.write_bytes(b"tampered evidence")
            with self.assertRaises(ValueError):
                verify_restore(expected, [archive])

    def test_missing_restore_fails_closed(self):
        with self.assertRaises(ValueError):
            verify_restore({"recording.anvil": "a" * 64}, [])

    def test_large_archive_hashes_without_unbounded_read(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "large.anvil"
            archive.write_bytes(b"evidence" * 400000)
            expected = recording_hashes([archive])
            verify_restore(expected, [archive])

    def test_invalid_manifest_paths_and_hashes_are_rejected(self):
        for name, digest in (("../recording.anvil", "a" * 64),
                             ("recording.anvil", "invalid"), ("recording.txt", "a" * 64)):
            with self.assertRaises(ValueError):
                verify_restore({name: digest}, [])

    def test_symlinked_archive_cannot_satisfy_restore_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            original = root / "original.anvil"
            original.write_bytes(b"evidence")
            link = root / "recording.anvil"
            link.symlink_to(original)
            with self.assertRaises(ValueError):
                verify_restore({"recording.anvil": recording_hashes([original])["original.anvil"]}, [link])
