"""ageha setup against scratch directories (no network: the venv step is checked, not installed)."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))


class SetupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        (base / "settings.json").write_text(json.dumps({"hooks": {"Stop": []}}))
        from ageha import setup
        self.setup = setup
        self.patches = [mock.patch.object(setup, "BIN", base / "bin"),
                        mock.patch.object(setup, "QWEN_SETTINGS", base / "settings.json"),
                        mock.patch.object(setup, "VENV", base / "venv")]
        for p in self.patches:
            p.start()
        self.base = base

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_check_reports_without_changing_anything(self):
        steps = self.setup.run(apply=False)
        self.assertFalse(any(s.ok for s in steps if s.name.startswith("link")))
        self.assertFalse((self.base / "bin").exists())
        self.assertNotIn("PostToolUse", (self.base / "settings.json").read_text())

    def test_apply_links_and_registers_once_and_keeps_a_backup(self):
        (self.base / "bin").mkdir()
        (self.base / "bin" / "claude-qwen").write_text("old launcher")
        with mock.patch.object(self.setup, "_venv", return_value=self.setup.Step("venv", True, "skipped")):
            self.setup.run(apply=True)
            self.setup.run(apply=True)  # idempotent
        link = self.base / "bin" / "ageha"
        self.assertEqual(link.resolve(), (HERE.parent / "bin" / "ageha").resolve())
        self.assertEqual((self.base / "bin" / "claude-qwen.bak-ageha").read_text(), "old launcher")
        hooks = json.loads((self.base / "settings.json").read_text())["hooks"]
        self.assertEqual(len(hooks["PostToolUse"]), 1)
        self.assertIn("edit_check.py", hooks["PostToolUse"][0]["hooks"][0]["command"])
        self.assertEqual(hooks["Stop"], [])  # other settings untouched

    def test_hook_from_another_checkout_is_replaced(self):
        other = {"matcher": "Edit", "hooks": [{"type": "command", "command": "python3 /elsewhere/hooks/edit_check.py"}]}
        (self.base / "settings.json").write_text(json.dumps({"hooks": {"PostToolUse": [other]}}))
        self.assertFalse(self.setup._edit_hook(apply=False).ok)
        self.setup._edit_hook(apply=True)
        post = json.loads((self.base / "settings.json").read_text())["hooks"]["PostToolUse"]
        self.assertEqual([h["command"] for e in post for h in e["hooks"]], [self.setup.EDIT_HOOK])

    def test_deps_are_pinned_exactly(self):
        d = self.setup.deps()
        self.assertTrue(all(v and v[0].isdigit() for v in d["python"].values()))


if __name__ == "__main__":
    unittest.main()


class DepsTest(unittest.TestCase):
    def test_drift_is_reported_and_unknown_packages_refused(self):
        from ageha import deps
        with mock.patch.object(deps, "installed_python", return_value={"langgraph": "0.1", "langgraph-checkpoint-sqlite": "3.1.3"}), \
                mock.patch.object(deps, "installed_tool", side_effect=lambda n: deps.setup.deps()["tools"][n]):
            rows = {n: (p, h) for n, p, h in deps.status()}
            self.assertNotEqual(*rows["langgraph"])
            import contextlib
            import io
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(deps.main([]), 1)
            self.assertIn("NG  langgraph", out.getvalue())
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(deps.try_upgrade("requests==1.0", apply=False), 2)
