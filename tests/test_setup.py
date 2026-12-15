"""ageha setup against scratch directories (no network: the venv step is checked, not installed)."""

import json
import os
import subprocess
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
        env = {**os.environ, "AGEHA_REGISTRY": str(HERE / "models.test.json"), "AGEHA_MODELS_OVERLAY": str(self.overlay),
               "XDG_DATA_HOME": str(base / "data")}
        self.patches = [mock.patch.object(setup, "BIN", base / "bin"), mock.patch.dict(os.environ, env, clear=True),
                        # no real npm or download (BrowserStepTest covers the step)
                        mock.patch.object(setup, "_browser", return_value=setup.Step("browser", True, "skipped")),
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

    def test_manager_timer_is_opt_in_follows_the_overlay_and_goes_away_with_it(self):
        step = self.setup._manager(apply=True)
        self.assertEqual(step.name, "manager timer")
        self.assertIn("off", step.detail)
        self.assertIn('"manager"', step.detail)
        self.assertFalse((self.base / "systemd").exists())
        models = json.loads(self.overlay.read_text())["models"]
        self.overlay.write_text(json.dumps({"models": models, "manager": {"on_calendar": "*:0/10"}}))
        self.assertFalse(self.setup._manager(apply=False).ok)
        self.assertTrue(self.setup._manager(apply=True).ok)
        service = (self.base / "systemd" / "ageha-manager.service").read_text()
        self.assertIn(f"ExecStart={self.base / 'bin' / 'ageha'} manager\n", service)
        self.assertIn("Environment=AGENT_TO_AGENT=1", service)
        self.assertIn("OnCalendar=*:0/10", (self.base / "systemd" / "ageha-manager.timer").read_text())
        self.assertTrue(self.setup._manager(apply=False).ok)  # idempotent
        self.assertIn("off", self.setup._pass_k(apply=False).detail)  # the pass^k timer stays off
        self.write_overlay(models)
        self.assertFalse(self.setup._manager(apply=False).ok)
        self.setup._manager(apply=True)
        self.assertEqual(list((self.base / "systemd").iterdir()), [])

    def test_removing_the_manager_timer_leaves_the_pass_k_timer(self):
        models = json.loads(self.overlay.read_text())["models"]
        both = {"pass_k": {"on_calendar": "Sun 03:00"}, "manager": {"on_calendar": "*:0/10"}}
        self.overlay.write_text(json.dumps({"models": models, **both}))
        self.assertTrue(self.setup._pass_k(apply=True).ok)
        self.assertTrue(self.setup._manager(apply=True).ok)
        self.overlay.write_text(json.dumps({"models": models, "pass_k": both["pass_k"]}))
        self.setup._manager(apply=True)
        self.assertEqual(sorted(p.name for p in (self.base / "systemd").iterdir()),
                         ["ageha-pass-k.service", "ageha-pass-k.timer"])
        self.assertTrue(self.setup._pass_k(apply=False).ok)

    def test_timers_off_and_removed_are_passing_steps(self):
        # an off or removed timer must not make `ageha setup` exit 1 for everyone who has not opted in
        models = json.loads(self.overlay.read_text())["models"]
        for step in (self.setup._pass_k, self.setup._manager):
            for apply in (False, True):
                off = step(apply=apply)
                self.assertTrue(off.ok, off)
                self.assertTrue(off.detail.startswith("off (opt-in"), off)
        self.overlay.write_text(json.dumps({"models": models, "pass_k": {"on_calendar": "Sun 03:00"},
                                            "manager": {"on_calendar": "*:0/10"}}))
        self.assertTrue(self.setup._pass_k(apply=True).ok)
        self.assertTrue(self.setup._manager(apply=True).ok)
        self.write_overlay(models)
        for step in (self.setup._pass_k, self.setup._manager):
            removed = step(apply=True)
            self.assertEqual((removed.ok, removed.detail), (True, "removed (not in the overlay)"))
            self.assertTrue(step(apply=True).ok)
        self.assertEqual(list((self.base / "systemd").iterdir()), [])

    def test_pass_k_service_defaults_to_k_3(self):
        models = json.loads(self.overlay.read_text())["models"]
        self.overlay.write_text(json.dumps({"models": models, "pass_k": {"on_calendar": "Sun 03:00"}}))
        step = self.setup._pass_k(apply=True)
        self.assertEqual((step.ok, step.detail), (True, "installed: Sun 03:00, k=3"))
        service = (self.base / "systemd" / "ageha-pass-k.service").read_text()
        self.assertEqual(service, "[Unit]\nDescription=ageha pass^k probe with the real models (ageha eval --real)\n\n"
                                  "[Service]\nType=oneshot\nEnvironment=AGENT_TO_AGENT=1\n"
                                  f"ExecStart={self.base / 'bin' / 'ageha'} eval --real -k 3\n")

    def test_a_timer_without_on_calendar_is_not_ok(self):
        models = json.loads(self.overlay.read_text())["models"]
        self.overlay.write_text(json.dumps({"models": models, "pass_k": {"k": 2}, "manager": {"k": 1}}))
        for step, key in ((self.setup._pass_k, "pass_k"), (self.setup._manager, "manager")):
            got = step(apply=True)
            self.assertFalse(got.ok)
            self.assertIn(f"{key}.on_calendar", got.detail)
        self.assertFalse((self.base / "systemd").exists())

    def test_deps_are_pinned_exactly(self):
        d = self.setup.deps()
        self.assertTrue(all(v and v[0].isdigit() for v in d["python"].values()))


FAKE_NPM = """#!%s
import json, os, sys
from pathlib import Path
with open(os.environ["CALLS"], "a") as f:
    f.write(json.dumps(["npm", *sys.argv[1:]]) + "\\n")
if os.environ.get("NPM_FAIL"):
    print("npm ERR! network unreachable", file=sys.stderr)
    sys.exit(1)
mods = Path(sys.argv[sys.argv.index("--prefix") + 1]) / "node_modules"
(mods / "@playwright" / "mcp").mkdir(parents=True, exist_ok=True)
(mods / "@playwright" / "mcp" / "package.json").write_text(json.dumps({"version": "0.0.87"}))
(mods / ".bin").mkdir(exist_ok=True)
for name in ("playwright", "playwright-mcp"):
    (mods / ".bin" / name).write_text(open(os.environ["FAKE_PLAYWRIGHT"]).read())
    (mods / ".bin" / name).chmod(0o755)
"""

FAKE_PLAYWRIGHT = """#!%s
import json, os, sys
from pathlib import Path
with open(os.environ["CALLS"], "a") as f:
    f.write(json.dumps(["playwright", *sys.argv[1:]]) + "\\n")
(Path.home() / ".cache" / "ms-playwright" / "chromium-1187").mkdir(parents=True, exist_ok=True)
"""


class BrowserStepTest(unittest.TestCase):
    """The `browser` step against a temp HOME and XDG_DATA_HOME, with a fake npm and Playwright on PATH."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.home, self.calls, fakebin = base / "home", base / "calls.jsonl", base / "fakebin"
        self.home.mkdir()
        fakebin.mkdir()
        (fakebin / "npm").write_text(FAKE_NPM % sys.executable)
        (fakebin / "npm").chmod(0o755)
        (base / "playwright.py").write_text(FAKE_PLAYWRIGHT % sys.executable)
        env = {"HOME": str(self.home), "XDG_DATA_HOME": str(base / "data"), "PATH": str(fakebin),
               "CALLS": str(self.calls), "FAKE_PLAYWRIGHT": str(base / "playwright.py")}
        self.env = mock.patch.dict(os.environ, env, clear=True)
        self.env.start()
        from agentkit import browser
        from ageha import setup
        self.browser, self.setup = browser, setup
        self.assertEqual(browser.install_dir(), base / "data" / "ageha" / "browser")

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def recorded(self) -> list[list[str]]:
        return [json.loads(line) for line in self.calls.read_text().splitlines()] if self.calls.exists() else []

    def install(self, chromium: bool) -> None:
        """A fake install as the fake npm makes it, without recording a call."""
        subprocess.run([os.environ["PATH"] + "/npm", "install", "--prefix", str(self.browser.install_dir())],
                       check=True, env={**os.environ, "CALLS": os.devnull})
        if chromium:
            (self.home / ".cache" / "ms-playwright" / "chromium-1187").mkdir(parents=True)

    def test_check_only_is_not_ok_without_the_install_and_ok_with_it(self):  # G3
        step = self.setup._browser(False)
        self.assertEqual((step.name, step.ok, step.detail), ("browser", False, "not installed"))
        self.install(chromium=True)
        step = self.setup._browser(False)
        self.assertEqual((step.ok, step.detail), (True, self.browser.MCP_PACKAGE))
        self.assertEqual(self.recorded(), [])

    def test_another_version_is_not_installed(self):
        self.install(chromium=True)
        meta = self.browser.install_dir() / "node_modules" / "@playwright" / "mcp" / "package.json"
        meta.write_text(json.dumps({"version": "0.0.41"}))
        self.assertEqual(self.setup._browser(False).detail, "not installed")

    def test_a_partial_install_is_not_installed_and_npm_reinstalls_it(self):
        self.install(chromium=True)
        meta = self.browser.install_dir() / "node_modules" / "@playwright" / "mcp" / "package.json"
        for broken in ("{not json", None):  # unreadable, then missing; the bin is still there
            with self.subTest(broken=broken):
                meta.unlink(missing_ok=True)
                if broken is not None:
                    meta.write_text(broken)
                self.assertTrue(self.browser.mcp_bin().exists())
                self.assertEqual(self.setup._browser(False).detail, "not installed")
        self.assertTrue(self.setup._browser(True).ok)
        self.assertEqual([c[:2] for c in self.recorded()], [["npm", "install"], ["playwright", "install"]])

    def test_apply_installs_the_package_then_chromium(self):  # G3
        step = self.setup._browser(True)
        self.assertEqual((step.ok, step.detail), (True, self.browser.MCP_PACKAGE))
        d = str(self.browser.install_dir())
        self.assertEqual(self.recorded(), [["npm", "install", "--prefix", d, "--no-fund", "--no-audit",
                                            self.browser.MCP_PACKAGE], ["playwright", "install", "chromium"]])
        self.assertTrue(self.setup._browser(False).ok)

    def test_missing_chromium_is_installed_without_npm(self):  # G5
        self.install(chromium=False)
        step = self.setup._browser(False)
        self.assertEqual((step.ok, step.detail), (False, "chromium not installed"))
        cache = self.home / ".cache" / "ms-playwright"
        (cache / "ffmpeg-1011").mkdir(parents=True)  # Playwright's other downloads share the cache
        (cache / "chromium-1187.lock").write_text("")  # a file, not a browser directory
        step = self.setup._browser(False)
        self.assertEqual((step.ok, step.detail), (False, "chromium not installed"))
        (Path(os.environ["PATH"]) / "npm").unlink()  # npm is not needed when the package is there
        self.assertTrue(self.setup._browser(True).ok)
        self.assertEqual(self.recorded(), [["playwright", "install", "chromium"]])
        self.assertTrue(self.setup._browser(False).ok)

    def test_failures_are_not_ok_steps(self):
        os.environ["NPM_FAIL"] = "1"
        step = self.setup._browser(True)
        self.assertFalse(step.ok)
        self.assertEqual(step.detail, "npm install failed: npm ERR! network unreachable")
        (Path(os.environ["PATH"]) / "npm").unlink()
        step = self.setup._browser(True)
        self.assertEqual((step.ok, step.detail), (False, "npm is not installed"))

    def test_run_ends_with_the_browser_step(self):
        with mock.patch.object(self.setup, "_browser", return_value=self.setup.Step("browser", True, "x")) as b:
            steps = self.setup.run(apply=False)
        b.assert_called_once_with(False)
        self.assertEqual(steps[-1].name, "browser")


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
