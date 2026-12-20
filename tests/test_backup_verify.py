from pathlib import Path
import tempfile
import unittest

from scripts.backup_verify import recording_hashes, verify_restore
from scripts.backup_restore_evidence import (compare_evidence, database_name, postgres_url,
                                             suite_hash)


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
