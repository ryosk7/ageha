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


if __name__ == "__main__":
    unittest.main()
