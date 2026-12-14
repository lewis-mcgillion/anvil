import shutil
import tempfile
import unittest
from pathlib import Path

from scripts.check_postgres_version import ROOT, SOURCES, check


class PostgresVersionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        for relative in SOURCES:
            (self.root / relative).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / relative, self.root / relative)

    def test_repository_agrees_on_one_major(self):
        self.assertEqual(check(), "18")

    def test_compose_drift_fails(self):
        path = self.root / "deploy/compose/compose.yaml"
        path.write_text(path.read_text().replace("postgres:18", "postgres:16"))
        with self.assertRaises(ValueError):
            check(self.root)

    def test_missing_version_fails(self):
        path = self.root / "README.md"
        path.write_text(path.read_text().replace("PostgreSQL 18", "PostgreSQL"))
        with self.assertRaises(ValueError):
            check(self.root)
