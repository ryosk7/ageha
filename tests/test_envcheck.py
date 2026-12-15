"""`ageha env check` (agentkit/envcheck.py; roadmap environment/S1, D-0067): the probes run through one call with the
implementer's access level, in a temporary linked worktree of the repository that is removed afterwards."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentkit import envcheck, runtimes, store  # noqa: E402


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True).stdout.strip()


class Fake:
    """Stands in for runtimes.call: records the request and what the cwd looked like during the call."""

    def __init__(self, results: dict[str, tuple[int | None, str]] | None = None, raise_exc: bool = False):
        self.results, self.raise_exc = results or {}, raise_exc
        self.req = None
        self.dot_git_is_file = None

    def __call__(self, model, req):
        self.req = req
        self.dot_git_is_file = (Path(req.cwd) / ".git").is_file()
        if self.raise_exc:
            raise runtimes.AgentError("boom")
        return runtimes.Reply(None, "", {"results": [{"name": n, "exit_code": c, "output": o}
                                                     for n, (c, o) in self.results.items()]}, "")


class EnvCheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self._root, store.ROOT = store.ROOT, base / "state"
        self._env = mock.patch.dict(os.environ, {"AGEHA_WORKMUX": "0", "AGENTKIT_STATE_DIR": str(base / "state")})
        self._env.start()
        self.repo = base / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "Gemfile").write_text("source 'https://rubygems.org'\n")
        (self.repo / "package.json").write_text("{}\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")
        self.repo = Path(_git(self.repo, "rev-parse", "--show-toplevel"))

    def tearDown(self):
        self._env.stop()
        store.ROOT = self._root
        self.tmp.cleanup()

    def run_check(self, fake: Fake, with_verify: bool = False) -> list[dict]:
        with mock.patch.object(runtimes, "call", fake):
            return envcheck.check(self.repo, object(), Path(self.tmp.name) / "logs", with_verify=with_verify)

    def assert_cleaned_up(self):
        self.assertEqual(len(_git(self.repo, "worktree", "list").splitlines()), 1)
        self.assertEqual(_git(self.repo, "branch", "--list", "ageha/*"), "")
        self.assertEqual(list((store.ROOT / "worktrees").glob("envcheck-*")), [])

    def test_g1_probes_in_order_and_cli_lines(self):
        self.assertEqual([n for n, _ in envcheck.probes(self.repo)],
                         ["git", "ruby", "bundle", "bundle check", "node", "npm"])
        fake = Fake({"git": (0, ""), "ruby": (127, "bash: ruby: command not found"), "bundle": (0, "Bundler 2"),
                     "bundle check": (0, "ok"), "node": (0, "v20"), "npm": (0, "10")})
        from ageha import cli
        out = io.StringIO()
        with mock.patch.object(runtimes, "call", fake), \
                mock.patch.object(cli.task, "_available_cast", return_value=mock.Mock(implementer=object())), \
                mock.patch.object(Path, "cwd", return_value=self.repo), redirect_stdout(out):
            rc = cli.cmd_env(["check"])
        self.assertEqual(rc, 1)
        self.assertEqual(out.getvalue().splitlines(), [
            "git ok git status --short",
            "ruby not found ruby -v",
            "    bash: ruby: command not found",
            "bundle ok bundle -v",
            "bundle check ok bundle check",
            "node ok node -v",
            "npm ok npm -v",
        ])

    def test_unreported_probe(self):
        results = self.run_check(Fake({"git": (0, "")}))
        self.assertEqual([r["name"] for r in results], ["git", "ruby", "bundle", "bundle check", "node", "npm"])
        self.assertEqual(results[1]["exit_code"], None)
        self.assertEqual(results[1]["output"], "not reported")

    def test_g2_classify(self):
        cases = [
            ({"exit_code": 0, "output": "fine"}, "ok"),
            ({"exit_code": None, "output": "Permission to use Bash has been denied."}, "denied"),
            ({"exit_code": None, "output": "This command is not allowed"}, "denied"),
            # Claude Code's refusal words, with a null or a non-zero exit, in any case (environment/S4)
            ({"exit_code": None, "output": "This command requires approval"}, "denied"),
            ({"exit_code": 1, "output": "This command REQUIRES APPROVAL"}, "denied"),
            # denied comes before not found when both texts are present
            ({"exit_code": 127, "output": "command not found; this command requires approval"}, "denied"),
            ({"exit_code": 127, "output": ""}, "not found"),
            ({"exit_code": 1, "output": "bash: bin/rails: No such file or directory"}, "not found"),
            ({"exit_code": 1, "output": "mkdir: Operation not permitted"}, "sandbox"),
            ({"exit_code": 1, "output": "touch: Read-only file system"}, "sandbox"),
            ({"exit_code": 1, "output": "bwrap: Can't mount"}, "sandbox"),
            ({"exit_code": 2, "output": "make: *** [verify] Error 2"}, "failed"),
            # `denied` needs both a null exit and denial words
            ({"exit_code": 126, "output": "bash: bin/rails: Permission denied"}, "failed"),
            ({"exit_code": None, "output": "not reported"}, "failed"),
        ]
        for result, want in cases:
            with self.subTest(result=result):
                self.assertEqual(envcheck.classify(result), want)

    def test_g3_access_and_verify_probe(self):
        fake = Fake()
        self.run_check(fake, with_verify=True)
        self.assertEqual(fake.req.access, "edit")
        self.assertEqual(fake.req.schema, envcheck.SCHEMA)
        self.assertTrue(fake.dot_git_is_file)  # the cwd is a linked worktree of the repo (G5), not the repo itself
        self.assertNotEqual(Path(fake.req.cwd).resolve(), self.repo.resolve())
        self.assertNotIn("verify", [n for n, _ in envcheck.probes(self.repo, with_verify=True)])
        (self.repo / "Makefile").write_text("verify:\n\ttrue\n")
        self.assertEqual(envcheck.probes(self.repo, with_verify=True)[-1], ("verify", "make verify"))
        self.assertNotIn("verify", [n for n, _ in envcheck.probes(self.repo)])
        self.run_check(fake, with_verify=True)
        self.assertIn("make verify", fake.req.prompt)

    def test_g5_linked_worktree_removed(self):
        fake = Fake()
        self.run_check(fake)
        self.assertTrue(fake.dot_git_is_file)
        self.assertNotEqual(Path(fake.req.cwd).resolve(), self.repo.resolve())
        self.assertTrue(str(fake.req.cwd).startswith(str(store.ROOT / "worktrees" / "envcheck-")))
        self.assert_cleaned_up()

    def test_defaults_name_and_log_dir(self):
        (self.repo / "Makefile").write_text("verify:\n\ttrue\n")
        fake = Fake()
        log_dir = Path(self.tmp.name) / "a" / "b" / "logs"
        with mock.patch.object(runtimes, "call", fake):
            results = envcheck.check(self.repo, object(), log_dir)  # with_verify defaults to off
            self.assertNotIn("verify", [r["name"] for r in results])
            self.assertEqual(fake.req.log, log_dir / "envcheck.txt")
            self.assertRegex(Path(fake.req.cwd).name, r"^envcheck-[0-9a-f]{8}$")
            envcheck.check(self.repo, object(), log_dir)  # an existing log dir is fine
        self.assert_cleaned_up()

    def test_g5_removed_when_call_raises(self):
        fake = Fake(raise_exc=True)
        with self.assertRaises(runtimes.AgentError):
            self.run_check(fake)
        self.assertTrue(fake.dot_git_is_file)
        self.assert_cleaned_up()


if __name__ == "__main__":
    unittest.main()
