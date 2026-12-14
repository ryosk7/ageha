"""The merge gate does not run make verify again on a tree the last round verified, when nothing was rebased."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentkit import events, store, task, verify  # noqa: E402
from agentkit.spec import parse  # noqa: E402

SPEC = parse("---\ntitle: Add div\nallowed_paths:\n  - calc.py\n---\n\nAdd div(a, b).\n")
OK = verify.Result(True, "make verify", "exit 0", "")


class GateReverify(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.wt = base / "wt"
        self.wt.mkdir()
        env = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t", "AGENTTRACE_ENV_FILE": "/dev/null"}
        for p in (mock.patch.dict(os.environ, env), mock.patch.object(store, "ROOT", base / "state")):
            p.start()
            self.addCleanup(p.stop)
        self.git("init", "-q", "-b", "main")
        self.commit("calc.py", "def add(a, b):\n    return a + b\n", "init")
        self.onto = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "-b", "work")
        self.commit("calc.py", "def add(a, b):\n    return a + b\n\n\ndef div(a, b):\n    return a / b\n", "round 1")
        self.t = store.Task(id="gate-task", repo=str(self.wt), base="main", base_sha=self.onto, mode="local",
                            title="Add div", worktree=str(self.wt))

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.wt), *args], check=True, capture_output=True,
                              text=True).stdout.strip()

    def commit(self, name, text, msg):
        (self.wt / name).write_text(text)
        self.git("add", "-A")
        self.git("commit", "-qm", msg)

    def tree(self):
        return self.git("rev-parse", "HEAD^{tree}")

    def prepare(self, onto=None):
        with mock.patch.object(task.verify, "run", return_value=OK) as run:
            task._prepare(self.t, SPEC, onto or self.onto)
        return run

    def assert_ran(self, run):
        run.assert_called_once()
        self.assertNotIn("gate_verify", self.t.rounds[-1] if self.t.rounds else {})

    def test_same_tree_verified_by_the_last_round_and_not_rebased_is_not_verified_again(self):
        self.t.rounds = [{"round": 1, "tree": "0" * 40, "verify_ok": False},
                         {"round": 2, "tree": self.tree(), "verify_ok": True}]
        run = self.prepare()
        run.assert_not_called()
        self.assertEqual(self.t.rounds[-1]["gate_verify"], "same tree as round 2, not rebased; not run again")
        self.assertNotIn("gate_verify", self.t.rounds[0])
        self.assertEqual(store.load(self.t.id).rounds[-1]["gate_verify"], self.t.rounds[-1]["gate_verify"])
        self.assertEqual(events.for_task(self.t.id), [])  # the skip appends no event
        # the squash still happens
        self.assertEqual(self.git("rev-list", "--count", f"{self.onto}..HEAD"), "1")

    def test_a_rebase_runs_verify(self):
        self.t.rounds = [{"round": 1, "tree": self.tree(), "verify_ok": True}]
        self.git("checkout", "-q", "main")
        self.commit("other.py", "x = 1\n", "upstream")
        moved = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "work")
        self.assert_ran(self.prepare(moved))

    def test_a_different_tree_runs_verify(self):
        self.t.rounds = [{"round": 1, "tree": self.tree(), "verify_ok": True}]
        self.commit("calc.py", "def add(a, b):\n    return b + a\n", "later edit")
        self.assert_ran(self.prepare())

    def test_a_failed_last_verify_runs_verify(self):
        self.t.rounds = [{"round": 1, "tree": self.tree(), "verify_ok": False}]  # e.g. an acceptance failure
        self.assert_ran(self.prepare())

    def test_a_last_round_without_verify_runs_verify(self):
        self.t.rounds = [{"round": 1, "tree": self.tree(), "verify_ok": True},
                         {"round": 2, "tree": self.tree()}]  # a round that made no changes and verified nothing
        self.assert_ran(self.prepare())

    def test_no_rounds_runs_verify(self):
        self.assert_ran(self.prepare())

    def test_a_failing_gate_verify_still_raises(self):
        bad = verify.Result(False, "make verify", "exit 2", "boom")
        with mock.patch.object(task.verify, "run", return_value=bad), self.assertRaises(task.GateFailure):
            task._prepare(self.t, SPEC, self.onto)

    def test_finalize_remote_skips_the_same_verified_tree(self):
        origin = Path(self.tmp.name) / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
        self.git("remote", "add", "origin", str(origin))
        self.git("push", "-q", "origin", f"{self.onto}:refs/heads/main")
        self.t.mode, self.t.branch = "remote", "work"
        self.t.rounds = [{"round": 1, "tree": self.tree(), "verify_ok": True}]
        gh = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "https://example.invalid/pr/1\n", ""))
        with mock.patch.object(task.verify, "run", return_value=OK) as run, \
                mock.patch.object(task, "_gh", gh), mock.patch.object(task, "_pr_body", return_value=""), \
                mock.patch.object(task, "_unavailable_reasons", return_value=["held for the test"]), \
                mock.patch.object(task, "_report", return_value=0):
            task._finalize_remote(self.t, SPEC, approved_by_human=False)
        run.assert_not_called()
        self.assertEqual(self.t.rounds[-1]["gate_verify"], "same tree as round 1, not rebased; not run again")


if __name__ == "__main__":
    unittest.main()
