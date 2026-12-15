"""git in the implementer's sandbox for any worktree layout (D-0067, environment/S3): sandbox_settings makes a
worktree's git common dir readable and only its own admin dir writable (agentkit/runtimes.py _git_dirs)."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from agentkit import runtimes  # noqa: E402


class SandboxGitDirsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name).resolve()
        self.home = self.base / "home"
        self.home.mkdir()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k != "AGEHA_VENV"}
        self.env.update({"HOME": str(self.home), "GIT_CONFIG_GLOBAL": "/dev/null",
                         "GIT_CONFIG_SYSTEM": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                         "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
                         "GIT_CEILING_DIRECTORIES": str(self.base),
                         "AGEHA_VENV": str(self.home / ".config" / "venv")})  # a forbidden venv: not listed

    def tearDown(self):
        self.tmp.cleanup()

    def _git(self, *args, stdin=""):
        return subprocess.run(["git", *args], check=True, capture_output=True, text=True, input=stdin,
                              env=self.env).stdout.strip()

    def _fs(self, cwd):
        with mock.patch.dict(os.environ, self.env, clear=True):
            box = runtimes.sandbox_settings(runtimes.Request("hi", cwd, self.base / "read.log", access="edit"))
        return box["sandbox"]["filesystem"]

    def test_worktree_of_a_bare_repository(self):  # G1
        repo = self.base / "dev" / "repo"
        bare = repo / ".bare"
        self._git("init", "-q", "--bare", "-b", "main", str(bare))
        tree = self._git("--git-dir", str(bare), "mktree")
        commit = self._git("--git-dir", str(bare), "commit-tree", tree, "-m", "init")
        self._git("--git-dir", str(bare), "update-ref", "refs/heads/main", commit)
        wt = repo / "feature"
        self._git("--git-dir", str(bare), "worktree", "add", "-q", "-b", "feature", str(wt), "main")
        admin = bare / "worktrees" / "feature"
        self.assertTrue(admin.is_dir())
        fs = self._fs(wt)
        self.assertIn(str(bare), fs["allowRead"])
        self.assertIn(str(admin), fs["allowRead"])
        self.assertEqual(fs["allowWrite"], [str(admin)])
        self.assertNotIn(str(bare), fs["allowWrite"])
        self.assertEqual(fs["allowRead"], [str(wt), *runtimes.TOOLCHAIN_READ, str(bare), str(admin)])

    def test_normal_clone_adds_nothing(self):  # G2
        repo = self.base / "repo"
        self._git("init", "-q", "-b", "main", str(repo))
        fs = self._fs(repo)
        self.assertNotIn("allowWrite", fs)
        self.assertEqual(fs["allowRead"], [str(repo), *runtimes.TOOLCHAIN_READ])

    def test_outside_a_repository_adds_nothing(self):  # G3
        plain = self.base / "plain"
        plain.mkdir()
        fs = self._fs(plain)
        self.assertNotIn("allowWrite", fs)
        self.assertEqual(fs["allowRead"], [str(plain), *runtimes.TOOLCHAIN_READ])
        self.assertEqual(runtimes._git_dirs(plain), ([], []))


if __name__ == "__main__":
    unittest.main()
