"""Per-repository role pins and disabled models (D-0071): registry, cast, queue, config show, env check, compete."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

import agentkit  # noqa: E402
from ageha import cli, compete, onboarding  # noqa: E402
from agentkit import envcheck, fit, queue, registry, settings, store  # noqa: E402
from agentkit import spec as specmod  # noqa: E402
from agentkit import task as taskmod  # noqa: E402

SPEC = "---\ntitle: Add div\nallowed_paths:\n  - calc.py\n---\n\nAdd div(a, b).\n"
REAL_POPEN = subprocess.Popen


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    (path / "calc.py").write_text("x = 1\n")
    _git(path, "add", "-A")
    _git(path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")
    return Path(_git(path, "rev-parse", "--show-toplevel"))


class ProjectRegistryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.state = self.base / "state"
        self.facts = self.base / "facts"
        self.overlay = self.base / "models.local.json"
        self.repo = _init_repo(self.base / "repo")
        self.other = _init_repo(self.base / "other")
        self.env = mock.patch.dict(os.environ, {
            "AGEHA_SETTINGS_DIR": str(self.base / "cfg"),
            "AGEHA_MODELS_OVERLAY": str(self.overlay),
            "AGEHA_REGISTRY": str(HERE / "models.test.json"),
            "AGENTKIT_STATE_DIR": str(self.state),
            "AGEHA_FACTS_DIR": str(self.facts),
            "AGENTKIT_CONFIG": str(self.base / "agentkit.json"),
            "AGEHA_REX": "0",
            "AGEHA_LANG": "en",
            "AGENTTRACE_ENV_FILE": "/dev/null",
        })
        self.env.start()
        self.root = mock.patch.object(store, "ROOT", self.state)
        self.root.start()

    def tearDown(self):
        from agentkit import tracing
        tracing.current = None
        self.root.stop()
        self.env.stop()
        self.tmp.cleanup()

    def _write_overlay(self, data: dict) -> None:
        self.overlay.write_text(json.dumps(data), encoding="utf-8")

    def _fake_graph(self, seen: dict):
        def run_task(rt, db):
            seen.update(cast=taskmod._cast_names(rt.cast), models=sorted(rt.models), task=rt.task.id)
            return {"exit_code": 0}
        fake = types.SimpleNamespace(Runtime=lambda **kw: types.SimpleNamespace(**kw), run_task=run_task)
        from agenttrace import otlp
        return [mock.patch.dict(sys.modules, {"agentkit.graph": fake}),
                mock.patch.object(agentkit, "graph", fake, create=True),
                mock.patch.object(otlp, "load_config", return_value=None)]

    def test_repository_wins_per_role_and_leaves_machine_and_other_repos_alone(self):
        self._write_overlay({"roles": {"implement": "a", "review": "b"}})
        root = settings.project_root(self.repo)
        settings.set_project(root, {"roles": {"implement": "c"}})
        self.assertEqual(registry.roles(self.repo), {"implement": "c", "review": "b"})
        self.assertEqual(registry.roles(), {"implement": "a", "review": "b"})
        self.assertEqual(registry.roles(self.other), {"implement": "a", "review": "b"})
        self.assertEqual(registry.roles(self.base), {"implement": "a", "review": "b"})

    def test_disabling_is_additive_and_scoped_to_repository(self):
        reg = self.base / "models.json"
        reg.write_text(json.dumps({"models": {
            "x": {"runtime": "claude-code", "family": "fx", "aliases": ["ax"]},
            "y": {"runtime": "claude-code", "family": "fy", "aliases": ["ay"]},
            "z": {"runtime": "codex-cli", "family": "fz", "aliases": ["az"]},
        }}))
        self._write_overlay({"models": {"y": {"disabled": True}}})
        with mock.patch.dict(os.environ, {"AGEHA_REGISTRY": str(reg)}):
            root = settings.project_root(self.repo)
            settings.set_project(root, {"disabled_models": ["x"]})
            self.assertEqual(sorted(registry.load(self.repo)), ["z"])
            self.assertEqual(sorted(registry.load()), ["x", "z"])
            self.assertEqual(sorted(registry.load(self.other)), ["x", "z"])
            self.assertEqual(registry.aliases(self.repo), {"az": "z"})
            self.assertEqual(registry.aliases(), {"ax": "x", "az": "z"})
            self.assertEqual(registry.get("z", self.repo).name, "z")
            with self.assertRaises(SystemExit):
                registry.get("x", self.repo)

    def test_g3_pin_to_unknown_or_project_disabled_model_stops_without_substitution(self):
        root = settings.project_root(self.repo)
        settings.set_project(root, {"roles": {"review": "ghost"}})
        with self.assertRaises(fit.NoModel) as ctx:
            taskmod._available_cast(repo=self.repo)
        self.assertIn("ghost", str(ctx.exception))
        self.assertIn("unknown or disabled", str(ctx.exception))

        settings.set_project(root, {"roles": {"review": "codex"}, "disabled_models": ["codex"]})
        with self.assertRaises(fit.NoModel) as ctx:
            taskmod._available_cast(repo=self.repo)
        self.assertIn("codex", str(ctx.exception))
        self.assertIn("unknown or disabled", str(ctx.exception))

    def test_cast_follows_repository_in_task_run(self):
        # Default models.test.json cast has implementer='impl'; pin 'claude' in self.repo only.
        root = settings.project_root(self.repo)
        settings.set_project(root, {"roles": {"implement": "claude"}, "disabled_models": ["agy"]})

        seen_repo: dict = {}
        patches = self._fake_graph(seen_repo)
        for p in patches:
            p.start()
        try:
            with redirect_stdout(io.StringIO()):
                rc = taskmod.run(self.repo, specmod.parse(SPEC), "main", "local")
        finally:
            for p in reversed(patches):
                p.stop()
        self.assertEqual(rc, 0)
        self.assertEqual(seen_repo["cast"]["implementer"], "claude")
        self.assertNotEqual(seen_repo["cast"]["reviewer"], "claude")
        self.assertNotIn("agy", seen_repo["models"])

        # G1/G2: another repository without project settings keeps the machine default cast.
        seen_other: dict = {}
        patches = self._fake_graph(seen_other)
        for p in patches:
            p.start()
        try:
            with redirect_stdout(io.StringIO()):
                rc = taskmod.run(self.other, specmod.parse(SPEC), "main", "local")
        finally:
            for p in reversed(patches):
                p.stop()
        self.assertEqual(rc, 0)
        self.assertEqual(seen_other["cast"]["implementer"], "impl")
        self.assertIn("agy", seen_other["models"])

    def test_queued_path_reserves_and_runs_repository_cast(self):
        root = settings.project_root(self.repo)
        # Pin implement and review to the same model so queue._reserve substitutes review and _queued_cast reports it.
        settings.set_project(root, {"roles": {"implement": "claude", "review": "claude"}})
        spec_file = self.base / "spec.md"
        spec_file.write_text(SPEC, encoding="utf-8")
        entry_id = queue.add(spec_file, self.repo)["id"]

        def fake_popen(cmd, *a, **kw):
            if list(cmd[:2]) == [queue.rexui.AGEHA, "queue"]:
                return mock.Mock(pid=os.getpid())
            return REAL_POPEN(cmd, *a, **kw)

        with mock.patch.object(subprocess, "Popen", side_effect=fake_popen):
            started = queue.fill()
        self.assertEqual(started, [entry_id])
        reserved = next(e for e in queue.entries() if e["id"] == entry_id)["cast"]
        self.assertEqual(reserved["implementer"], "claude")
        self.assertNotEqual(reserved["reviewer"], "claude")

        seen: dict = {}
        patches = self._fake_graph(seen)
        for p in patches:
            p.start()
        try:
            with mock.patch.dict(os.environ, {queue.ENTRY_ENV: entry_id}), redirect_stdout(io.StringIO()):
                rc = taskmod.run(self.repo, specmod.parse(SPEC), "main", "local")
        finally:
            for p in reversed(patches):
                p.stop()
        self.assertEqual(rc, 0)
        self.assertEqual(seen["cast"], reserved)
        self.assertTrue(any("review pinned to claude: substituted by" in ln for ln in taskmod.last_substitutions),
                        taskmod.last_substitutions)

    def test_config_show_formats_roles_and_disabled_models(self):
        self._write_overlay({"roles": {"implement": "a", "review": "b"}})
        root = settings.project_root(self.repo)
        pfile = str(settings.project_file(root))
        settings.set_project(root, {"roles": {"implement": "c"}, "disabled_models": ["x"]})

        lines: list[str] = []
        rc = onboarding.main(["show", "--project", "-C", str(self.repo)], out=lines.append)
        self.assertEqual(rc, 0)
        self.assertIn(f'  roles = {{"implement": "c", "review": "b"}}   (implement: {pfile}; review: models.local.json)',
                      lines)
        self.assertIn(f'  disabled_models = ["x"]   ({pfile})', lines)

        # Without project settings (and outside a git repo), machine pins are attributed to models.local.json.
        lines.clear()
        rc = onboarding.main(["show", "-C", str(self.base)], out=lines.append)
        self.assertEqual(rc, 0)
        self.assertIn('  roles = {"implement": "a", "review": "b"}   '
                      '(implement: models.local.json; review: models.local.json)', lines)
        self.assertIn('  disabled_models = []   (default)', lines)

        # With no pins at all, roles shows (default).
        self.overlay.unlink()
        lines.clear()
        rc = onboarding.main(["show", "-C", str(self.other)], out=lines.append)
        self.assertEqual(rc, 0)
        self.assertIn('  roles = {}   (default)', lines)
        self.assertIn('  disabled_models = []   (default)', lines)

    def test_env_check_follows_repository_implementer(self):
        root = settings.project_root(self.repo)
        settings.set_project(root, {"roles": {"implement": "codex"}})
        seen_model = []

        def fake_check(repo, implementer, log_dir, with_verify=False):
            seen_model.append((repo, implementer))
            return [{"name": "git", "command": "git status --short", "exit_code": 0, "output": ""}]

        out = io.StringIO()
        with mock.patch.object(envcheck, "check", side_effect=fake_check), \
                mock.patch.object(Path, "cwd", return_value=self.repo), redirect_stdout(out):
            rc = cli.cmd_env(["check"])
        self.assertEqual(rc, 0)
        self.assertEqual(len(seen_model), 1)
        self.assertEqual(seen_model[0][0], self.repo)
        self.assertEqual(seen_model[0][1].name, "codex")

    def test_compete_follows_repository_roles(self):
        reg = self.base / "models.json"
        reg.write_text(json.dumps({"models": {
            "m_fast": {"runtime": "claude-code", "family": "f1", "tool_use": 2, "cost": 0, "concurrency": 2},
            "m_serial": {"runtime": "claude-code", "family": "f2", "tool_use": 2, "cost": 2, "concurrency": 1},
            "m_rev": {"runtime": "codex-cli", "family": "f3", "reasoning": 3, "calibration": 3, "structured": 3,
                      "tool_use": 2, "concurrency": 4},
        }}))
        spec = self.base / "spec.md"
        spec.write_text(SPEC, encoding="utf-8")
        with mock.patch.dict(os.environ, {"AGEHA_REGISTRY": str(reg)}):
            settings.set_project(settings.project_root(self.repo), {"roles": {"implement": "m_serial"}})
            err = io.StringIO()
            with redirect_stderr(err):
                rc = compete.main([str(spec), "-C", str(self.repo)])
            self.assertEqual(rc, 2)
            self.assertIn("one request at a time", err.getvalue())


if __name__ == "__main__":
    unittest.main()
