"""Tests for bin/ageha-local-automode-off."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "bin" / "ageha-local-automode-off"
SETTINGS = {"env": {"CLAUDE_CODE_AUTO_MODE_MODEL": "local-model", "CLAUDE_CODE_AUTO_MODE_SERVER": "0", "KEEP": "1"},
            "hooks": {"Stop": []}, "permissions": {"defaultMode": "auto"}}


class AutomodeOffTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = Path(self.tmp.name) / "settings.json"
        self.settings.write_text(json.dumps(SETTINGS))

    def tearDown(self):
        self.tmp.cleanup()

    def run_script(self, today, *extra):
        return subprocess.run([sys.executable, str(SCRIPT), "--settings", str(self.settings), "--today", today,
                               "--cutoff", "2027-01-15", *extra], capture_output=True, text=True)

    def load(self):
        return json.loads(self.settings.read_text())

    def test_before_cutoff_changes_nothing(self):
        r = self.run_script("2027-01-14")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(self.load(), SETTINGS)
        self.assertIn("not yet", r.stdout)

    def test_on_cutoff_switches_and_backs_up(self):
        r = self.run_script("2027-01-15")
        self.assertEqual(r.returncode, 0, r.stderr)
        s = self.load()
        self.assertEqual(s["permissions"]["defaultMode"], "default")
        self.assertEqual(s["env"], {"KEEP": "1"})
        self.assertEqual(s["hooks"], {"Stop": []})
        backup = self.settings.with_name("settings.json.bak-automode-20270115")
        self.assertEqual(json.loads(backup.read_text()), SETTINGS)

    def test_idempotent(self):
        self.run_script("2027-01-15")
        first = self.settings.read_text()
        r = self.run_script("2027-02-01")
        self.assertIn("already switched", r.stdout)
        self.assertEqual(self.settings.read_text(), first)

    def test_dry_run(self):
        r = self.run_script("2027-01-20", "--dry-run")
        self.assertIn("would set", r.stdout)
        self.assertEqual(self.load(), SETTINGS)

    def test_broken_settings_left_untouched(self):
        self.settings.write_text("{not json")
        r = self.run_script("2027-01-20")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.settings.read_text(), "{not json")


if __name__ == "__main__":
    unittest.main()
