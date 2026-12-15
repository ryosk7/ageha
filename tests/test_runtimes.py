"""Runtime read-only enforcement and claude-code settings/environment (agentkit/runtimes.py)."""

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

from agentkit import registry, runtimes  # noqa: E402


class ReadOnlyRuntimeTest(unittest.TestCase):
    def _make_fake(self, root: Path) -> tuple[Path, Path, Path]:
        argv_f, env_f = root / "argv.json", root / "env.json"
        fake = root / "fake-claude"
        fake.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            f"Path({str(argv_f)!r}).write_text(json.dumps(sys.argv[1:]))\n"
            f"Path({str(env_f)!r}).write_text(json.dumps(dict(os.environ)))\n"
            "print(json.dumps({'type': 'result', 'is_error': False, 'session_id': 's1', 'result': 'ok'}))\n"
        )
        fake.chmod(0o755)
        return fake, argv_f, env_f

    def test_read_only_set_contains_only_claude_code(self):
        self.assertEqual(runtimes.READ_ONLY, {"claude-code"})
        self.assertNotIn("codex-cli", runtimes.READ_ONLY)
        self.assertNotIn("agy-cli", runtimes.READ_ONLY)

    def test_claude_code_read_confines_reads_disables_hooks_and_strips_add_dir_claude_md_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            fake, argv_f, env_f = self._make_fake(t)
            model = registry._model("m", {"runtime": "claude-code", "command": str(fake)})
            env_patch = {"AGEHA_FACTS_DIR": str(t / "facts"),
                         "CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD": "1"}
            with mock.patch.dict(os.environ, env_patch):
                runtimes.call(model, runtimes.Request("hi", t, t / "read.log", access="read"))
            argv = json.loads(argv_f.read_text())
            env = json.loads(env_f.read_text())
            self.assertEqual(argv[argv.index("--tools") + 1], "Read,Grep,Glob")
            self.assertEqual(argv[argv.index("--allowedTools") + 1], "Read,Grep,Glob")
            cfg = json.loads(argv[argv.index("--settings") + 1])
            self.assertNotIn("sandbox", cfg)
            self.assertIs(cfg["disableAllHooks"], True)
            self.assertIs(cfg["permissions"]["blockReadsOutsideWorkingDirectories"], True)
            deny = cfg["permissions"]["deny"]
            for p in runtimes.SECRET_PATHS:
                self.assertIn(f"Read({p})", deny)
                self.assertIn(f"Edit({p})", deny)
            self.assertNotIn("CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD", env)

            # probe and edit remain unchanged (sandbox present, no disableAllHooks, env preserved)
            for access in ("probe", "edit"):
                with self.subTest(access=access), mock.patch.dict(os.environ, env_patch):
                    runtimes.call(model, runtimes.Request("hi", t, t / f"{access}.log", access=access))
                argv2 = json.loads(argv_f.read_text())
                env2 = json.loads(env_f.read_text())
                cfg2 = json.loads(argv2[argv2.index("--settings") + 1])
                self.assertIn("sandbox", cfg2)
                self.assertNotIn("disableAllHooks", cfg2)
                self.assertEqual(env2.get("CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD"), "1")


class SandboxReadPathsTest(unittest.TestCase):
    """The LangGraph venv that sandbox_settings makes readable, and what it leaves unchanged: a real main
    checkout plus a linked worktree under a temp dir, HOME pointed at a temp dir."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.home = self.base / "home"
        self.home.mkdir()
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k != "AGEHA_VENV"}
        self.env.update({"HOME": str(self.home), "GIT_CONFIG_GLOBAL": "/dev/null",
                         "GIT_CONFIG_SYSTEM": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                         "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
        for args in (("init", "-q", "-b", "main"), ("commit", "-q", "--allow-empty", "-m", "init"),
                     ("worktree", "add", "-q", str(self.base / "wt"))):
            subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True, env=self.env)
        self.wt = self.base / "wt"

    def tearDown(self):
        self.tmp.cleanup()

    def _box(self, extra=None, cwd=None):
        with mock.patch.dict(os.environ, {**self.env, **(extra or {})}, clear=True):
            return runtimes.sandbox_settings(runtimes.Request("hi", cwd or self.wt, self.base / "read.log",
                                                              access="edit"))

    def _allow(self, box):
        return box["sandbox"]["filesystem"]["allowRead"]

    def test_venv_is_listed_and_honours_ageha_venv(self):
        default = self.home / ".local" / "share" / "ageha" / "venv"
        self.assertIn(str(default), self._allow(self._box()))
        v = self.base / "elsewhere" / "venv"
        allow = self._allow(self._box({"AGEHA_VENV": str(v)}))
        self.assertIn(str(v), allow)
        self.assertNotIn(str(default), allow)

    def test_venv_at_forbidden_locations_is_skipped_and_elsewhere_is_listed(self):
        for bad in (self.home, self.home.parent, self.home / ".config", self.home / ".config" / "venv",
                    self.home / ".ssh" / "v", self.home / ".aws", self.home / ".gnupg" / "x" / "venv",
                    self.home / ".netrc", self.home / ".git-credentials", self.home / ".git-credentials" / "v",
                    self.base / "proj" / ".env" / "venv", self.base / ".env.local" / "venv",
                    self.base / "prod.env" / "venv"):
            with self.subTest(venv=bad):
                allow = self._allow(self._box({"AGEHA_VENV": str(bad)}))
                self.assertNotIn(str(bad), allow)
                for p in map(Path, allow):
                    self.assertFalse(p == self.home or self.home.is_relative_to(p), p)
                    for s in (".config", ".ssh", ".aws", ".gnupg", ".netrc", ".git-credentials"):
                        self.assertFalse(p == self.home / s or p.is_relative_to(self.home / s), p)
                    for c in p.parts:
                        self.assertFalse(c == ".env" or c.startswith(".env.") or c.endswith(".env"), p)
        for good in (self.home / "venvs" / "lg", self.base / "envs" / "venv", self.home / ".netrc-tools" / "v"):
            with self.subTest(venv=good):
                self.assertIn(str(good), self._allow(self._box({"AGEHA_VENV": str(good)})))

    def test_everything_but_the_venv_entry_is_unchanged(self):
        with_venv = self._box({"AGEHA_VENV": str(self.base / "venv")})
        without = self._box({"AGEHA_VENV": str(self.home / ".config" / "venv")})
        self.assertEqual(self._allow(with_venv), [*self._allow(without), str(self.base / "venv")])
        common = (self.repo / ".git").resolve()
        self.assertEqual(self._allow(without), [str(self.wt), *runtimes.TOOLCHAIN_READ, str(common),
                                                str(common / "worktrees" / "wt")])
        sb = with_venv["sandbox"]
        self.assertEqual(sb["filesystem"]["denyRead"], ["~/"])
        self.assertEqual(sb["network"], {"allowedDomains": []})
        self.assertEqual({k: sb[k] for k in ("enabled", "failIfUnavailable", "allowUnsandboxedCommands")},
                         {"enabled": True, "failIfUnavailable": True, "allowUnsandboxedCommands": False})
        self.assertEqual(set(sb["filesystem"]), {"denyRead", "allowRead", "allowWrite"})
        self.assertEqual(sb["filesystem"]["allowWrite"], [str(common / "worktrees" / "wt")])
        self.assertEqual(with_venv["permissions"], without["permissions"])
        self.assertEqual(with_venv["permissions"]["deny"],
                         [f"{t}({p})" for p in runtimes.SECRET_PATHS for t in ("Read", "Edit")])

    def test_git_common_dir_readable_only_for_a_linked_worktree_and_never_writable(self):
        common = (self.repo / ".git").resolve()
        for entry in self._allow(self._box({"AGEHA_VENV": str(self.base / "venv")}, cwd=self.repo)):
            if entry == str(self.repo):
                continue
            p = Path(entry)
            self.assertFalse(p == common or common.is_relative_to(p), entry)  # G2: a normal clone adds nothing
        fs = self._box({"AGEHA_VENV": str(self.base / "venv")}, cwd=self.wt)["sandbox"]["filesystem"]
        self.assertIn(str(common), fs["allowRead"])
        for entry in fs["allowWrite"]:
            p = Path(entry)
            self.assertFalse(p == common or common.is_relative_to(p), entry)


class BrowserArgsTest(unittest.TestCase):
    """environment/S6 (D-0067): the confined browser as an MCP server, operate for the implementer, look for
    reviewers, and nothing when it is not installed or the repository has no dev command."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(os.path.realpath(tmp.name))
        self.repo = self.base / "repo"
        self.mcp = self.base / "data" / "ageha" / "browser" / "node_modules" / ".bin" / "playwright-mcp"
        self.mcp.parent.mkdir(parents=True)
        self.mcp.write_text("#!/bin/sh\n")
        self.mcp.chmod(0o755)
        dev = self.repo / "bin" / "dev"
        dev.parent.mkdir(parents=True)
        dev.write_text("#!/bin/sh\n")
        dev.chmod(0o755)
        self.logs = self.base / "logs"
        env = mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": str(self.base / "facts"),
                                           "XDG_DATA_HOME": str(self.base / "data")})
        env.start()
        self.addCleanup(env.stop)
        self.model = registry.Model(name="m", runtime="claude-code", family="f")

    def _args(self, access, browser="", name="x"):
        req = runtimes.Request("hi", self.repo, self.logs / f"{name}.log", access=access, browser=browser)
        return runtimes._claude_code_args(self.model, req, "acceptEdits")

    @staticmethod
    def _allowed(cmd):
        return cmd[cmd.index("--allowedTools") + 1].split(",")

    def test_implementer_operates_and_reviewer_only_looks(self):  # G2
        from agentkit import browser
        impl = self._args("edit", "operate", "impl")
        review = self._args("probe", "look", "review")
        for cmd, name in ((impl, "impl"), (review, "review")):
            self.assertIn("--strict-mcp-config", cmd)
            cfg = Path(cmd[cmd.index("--mcp-config") + 1])
            self.assertEqual(cfg, self.logs / f"{name}.mcp.json")
            server = json.loads(cfg.read_text())["mcpServers"]["playwright"]
            self.assertTrue(server["command"].endswith("bin/ageha"))
            self.assertEqual(server["args"], ["browser", "serve", "--out", str(self.logs / "browser")])
            self.assertFalse([t for t in self._allowed(cmd) if "evaluate" in t or "upload" in t or "run_code" in t])
        self.assertLessEqual(set(browser.OPERATE), set(self._allowed(impl)))
        self.assertLessEqual(set(browser.LOOK), set(self._allowed(review)))
        for t in ("browser_click", "browser_type", "browser_fill_form", "browser_press_key", "browser_drag"):
            self.assertNotIn(f"mcp__playwright__{t}", self._allowed(review))
        # the call's own tools are still allowed
        self.assertEqual(self._allowed(impl)[:len(runtimes.EDIT_ALLOWED)], list(runtimes.EDIT_ALLOWED))
        probe = runtimes.ACCESS_TOOLS["probe"].split(",")
        self.assertEqual(self._allowed(review)[:len(probe)], probe)
        self.assertEqual(review[review.index("--tools") + 1], runtimes.ACCESS_TOOLS["probe"])

    def test_without_install_or_dev_command_the_args_are_as_today(self):  # G3
        for access, mode in (("edit", "operate"), ("probe", "look")):
            today = self._args(access)
            self.assertNotIn("--mcp-config", today)
            self.mcp.unlink()
            self.assertEqual(self._args(access, mode), today)
            self.mcp.write_text("#!/bin/sh\n")
            (self.repo / "bin" / "dev").chmod(0o644)
            self.assertEqual(self._args(access, mode), today)
            (self.repo / "bin" / "dev").chmod(0o755)
            (self.repo / ".ageha").mkdir(exist_ok=True)
            (self.repo / ".ageha" / "browser.json").write_text("{not json")  # broken config: no browser, no error
            self.assertEqual(self._args(access, mode), today)
            (self.repo / ".ageha" / "browser.json").unlink()
        self.assertFalse(list(self.logs.glob("*.mcp.json")) if self.logs.exists() else [])

    def test_agents_ask_for_operate_and_look(self):
        from agentkit import agents
        seen = []

        def fake_call(model, req):
            seen.append(req.browser)
            return runtimes.Reply("s", "", {"verdict": "approve", "findings": []}, "")
        with mock.patch.object(agents, "call", side_effect=fake_call), \
                mock.patch.object(agents, "valid_review", return_value=True), \
                mock.patch.object(agents, "normalize_review", side_effect=lambda r, *_: r):
            agents.implement(self.model, self.repo, "do", self.logs / "i.log")
            agents.review_code(self.model, self.repo, "look", self.logs / "r.log", self.base)
            agents.judge_call(self.model, "contract", self.repo, "c", {}, self.logs / "c.log", self.base)
        self.assertEqual(seen, ["operate", "look", ""])


if __name__ == "__main__":
    unittest.main()
