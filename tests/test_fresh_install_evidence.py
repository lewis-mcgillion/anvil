import unittest

from scripts import fresh_install_evidence as install


class FreshInstallEvidenceTests(unittest.TestCase):
    def test_follows_the_single_shell_block_in_the_compose_readme(self):
        commands = install.readme_commands()
        self.assertIn("anvil-init-runtime-role.sh", commands)
        self.assertIn("docker compose up -d --build api", commands)

    def test_records_each_step_and_stops_at_the_first_failure(self):
        steps = []
        install.run(steps, "succeeds", ["true"], {"PATH": "/usr/bin:/bin"})
        with self.assertRaises(RuntimeError):
            install.run(steps, "fails", ["false"], {"PATH": "/usr/bin:/bin"})
        self.assertEqual([(step["step"], step["exit_code"]) for step in steps],
                         [("succeeds", 0), ("fails", 1)])
