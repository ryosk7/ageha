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
        self.config_dir = base / "impl-config"
        self.config_dir.mkdir()
        (self.config_dir / "settings.json").write_text(json.dumps({"hooks": {"Stop": []}}))
        self.overlay = base / "models.local.json"
        self.write_overlay({"impl": {"config_dir": str(self.config_dir), "aliases": ["my-local"]}})
        from ageha import setup
        self.setup = setup
        env = {**os.environ, "AGEHA_REGISTRY": str(HERE / "models.test.json"), "AGEHA_MODELS_OVERLAY": str(self.overlay)}
        self.patches = [mock.patch.object(setup, "BIN", base / "bin"), mock.patch.dict(os.environ, env, clear=True),
                        mock.patch.object(setup, "VENV", base / "venv"),
                        mock.patch.object(setup, "SYSTEMD", base / "systemd"),
                        mock.patch.object(setup, "SYSTEMCTL", "true"),
                        mock.patch.object(setup, "ORCHESTRATOR_SETTINGS", base / "orchestrator-settings.json")]
        for p in self.patches:
            p.start()
        self.base = base

    def write_overlay(self, models: dict):
        self.overlay.write_text(json.dumps({"models": models}))

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def settings(self) -> dict:
        return json.loads((self.config_dir / "settings.json").read_text())

    def test_check_reports_without_changing_anything(self):
        steps = self.setup.run(apply=False)
        self.assertFalse(any(s.ok for s in steps if s.name.startswith("link")))
        self.assertFalse((self.base / "bin").exists())
        self.assertNotIn("PostToolUse", json.dumps(self.settings()))

    def test_apply_links_aliases_registers_the_edit_hook_once_and_keeps_a_backup(self):
        (self.base / "bin").mkdir()
        (self.base / "bin" / "my-local").write_text("old launcher")
        with mock.patch.object(self.setup, "_venv", return_value=self.setup.Step("venv", True, "skipped")):
            self.setup.run(apply=True)
            self.setup.run(apply=True)  # idempotent
        self.assertEqual((self.base / "bin" / "ageha").resolve(), (HERE.parent / "bin" / "ageha").resolve())
        self.assertEqual((self.base / "bin" / "my-local.bak-ageha").read_text(), "old launcher")
        self.assertEqual((self.base / "bin" / "my-local").resolve(), self.setup.AGENT_LAUNCHER.resolve())
        hooks = self.settings()["hooks"]
        self.assertEqual(len(hooks["PostToolUse"]), 1)
        self.assertIn("edit_check.py", hooks["PostToolUse"][0]["hooks"][0]["command"])
        self.assertEqual(hooks["Stop"], [])  # other settings untouched

    def test_the_decision_ledger_hook_goes_to_the_orchestrator_only(self):
        orch = self.base / "orchestrator-settings.json"
        orch.write_text(json.dumps({"hooks": {"SessionStart": [
            {"hooks": [{"type": "command", "command": "python3 /x/hooks/hygiene_notice.py"}]},
            {"hooks": [{"type": "command", "command": "python3 /elsewhere/hooks/decisions_notice.py"}]}]}}))
        self.assertFalse(self.setup._decisions_hook(apply=False).ok)
        with mock.patch.object(self.setup, "_venv", return_value=self.setup.Step("venv", True, "skipped")):
            self.setup.run(apply=True)
            self.setup.run(apply=True)
        start = json.loads(orch.read_text())["hooks"]["SessionStart"]
        self.assertEqual([h["command"] for e in start for h in e["hooks"]],
                         ["python3 /x/hooks/hygiene_notice.py", self.setup.DECISIONS_HOOK])
        self.assertNotIn("matcher", start[-1])  # startup, resume, clear and compact
        self.assertNotIn("decisions_notice", json.dumps(self.settings()))  # never in an implementer's config

    def test_hook_from_another_checkout_is_replaced(self):
        other = {"matcher": "Edit", "hooks": [{"type": "command", "command": "python3 /elsewhere/hooks/edit_check.py"}]}
        (self.config_dir / "settings.json").write_text(json.dumps({"hooks": {"PostToolUse": [other]}}))
        path = self.config_dir / "settings.json"
        self.assertFalse(self.setup._edit_hook(path, apply=False).ok)
        self.setup._edit_hook(path, apply=True)
        post = self.settings()["hooks"]["PostToolUse"]
        self.assertEqual([h["command"] for e in post for h in e["hooks"]], [self.setup.EDIT_HOOK])

    def test_a_model_behind_an_endpoint_needs_its_port_and_served_id(self):
        self.write_overlay({"impl": {"endpoint": "http://127.0.0.2:8081"}})
        step = next(s for s in self.setup._connections() if s.name == "connection impl")
        self.assertFalse(step.ok)
        self.assertIn("proxy_port", step.detail)
        self.assertIn("model_id", step.detail)

    def test_pass_k_timer_is_opt_in_follows_the_overlay_and_goes_away_with_it(self):
        self.assertIn("off", self.setup._pass_k(apply=True).detail)
        self.assertFalse((self.base / "systemd").exists())
        models = json.loads(self.overlay.read_text())["models"]
        self.overlay.write_text(json.dumps({"models": models, "pass_k": {"on_calendar": "Sun 03:00", "k": 2}}))
        self.assertFalse(self.setup._pass_k(apply=False).ok)
        self.assertTrue(self.setup._pass_k(apply=True).ok)
        service = (self.base / "systemd" / "ageha-pass-k.service").read_text()
        self.assertIn("eval --real -k 2", service)
        self.assertIn("OnCalendar=Sun 03:00", (self.base / "systemd" / "ageha-pass-k.timer").read_text())
        self.assertTrue(self.setup._pass_k(apply=False).ok)  # idempotent
        self.write_overlay(models)
        self.assertFalse(self.setup._pass_k(apply=False).ok)
        self.setup._pass_k(apply=True)
        self.assertEqual(list((self.base / "systemd").iterdir()), [])

    def test_deps_are_pinned_exactly(self):
        d = self.setup.deps()
        self.assertTrue(all(v and v[0].isdigit() for v in d["python"].values()))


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
