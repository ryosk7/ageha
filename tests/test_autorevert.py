"""`ageha merged` and `ageha revert ID` (agentkit/autorevert.py; roadmap team/S6, D-0051): the person is told what
merged without them, and a person at a terminal can revert one at once through a PR."""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from ageha import cli  # noqa: E402
from agentkit import autorevert, events, human, settings, store  # noqa: E402
from agentkit.store import Status, Task  # noqa: E402

NOW = 2_000_000_000.0
DAY = 86400

FAKE_GH = """#!{python}
import json, os, sys
with open(os.environ["FAKE_GH_LOG"], "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1:3] == ["pr", "create"]:
    print("Creating pull request...")
    print("https://github.com/o/r/pull/9")
elif sys.argv[1:3] != ["pr", "merge"]:
    sys.exit(2)
"""


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


class StateMixin:
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._old_root = store.ROOT
        store.ROOT = self.root / "state"
        self._env = mock.patch.dict(os.environ, {"AGEHA_SETTINGS_DIR": str(self.root / "settings")})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        store.ROOT = self._old_root
        self.tmp.cleanup()

    def task(self, tid, status=Status.MERGED, repo="", merge_commit="abc", pr="https://github.com/o/r/pull/1"):
        t = Task(id=tid, repo=str(repo), base="main", base_sha="0" * 40, mode="remote", title=f"title {tid}",
                 status=status, merge_commit=merge_commit, pr_url=pr)
        t.save()
        return t

    def merged_event(self, tid, ts, human_, pr="https://github.com/o/r/pull/1"):
        with mock.patch.object(events.time, "time", return_value=ts):
            events.append(tid, "merged", commit="abc", pr=pr, human=human_)


class UnseenTest(StateMixin, unittest.TestCase):
    def test_lists_only_unapproved_pr_merges_after_the_seen_time_once(self):  # G1
        autorevert.mark_seen(NOW - DAY)
        for tid, ts, h in (("t-old", NOW - 2 * DAY, False), ("t-human", NOW - 3600, True),
                           ("t-a", NOW - 7200, False), ("t-b", NOW - 600, False)):
            self.task(tid)
            self.merged_event(tid, ts, h)
        self.task("t-local", pr=None)
        self.merged_event("t-local", NOW - 60, False, pr=None)
        self.task("t-running", status=Status.RUNNING)
        self.merged_event("t-running", NOW - 60, False)
        self.assertEqual([t.id for t in autorevert.unseen(NOW)], ["t-b", "t-a"])
        autorevert.mark_seen(NOW)
        self.assertEqual(autorevert.unseen(NOW), [])
        self.assertEqual([t.id for t in autorevert.unseen(NOW, since=NOW - 7 * DAY)], ["t-b", "t-a", "t-old"])

    def test_without_a_seen_record_the_last_week(self):
        for tid, ts in (("t-8d", NOW - 8 * DAY), ("t-6d", NOW - 6 * DAY)):
            self.task(tid)
            self.merged_event(tid, ts, False)
        self.assertEqual([t.id for t in autorevert.unseen(NOW)], ["t-6d"])

    def test_cli_prints_then_marks_seen_and_all_marks_nothing(self):
        self.task("t-a")
        self.merged_event("t-a", NOW - 60, False)
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(cli.time, "time", return_value=NOW):
            self.assertEqual(cli.main(["merged", "--all"]), 0)
            self.assertFalse((store.ROOT / "merged.seen").exists())
            self.assertEqual(cli.main(["merged"]), 0)
            self.assertEqual(cli.main(["merged"]), 0)
        lines = out.getvalue().splitlines()
        short = store.short_id("t-a")
        expected = f"{short} 2033-05-18 03:32 UTC PR https://github.com/o/r/pull/1 title t-a"
        self.assertEqual(lines[:2], [expected, expected])
        self.assertEqual(len(lines), 3)
        self.assertNotIn(short, lines[2])
        self.assertEqual(float((store.ROOT / "merged.seen").read_text()), NOW)


class RefusalTest(StateMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self._run = mock.patch.object(subprocess, "run", side_effect=AssertionError("a command ran"))
        self._run.start()

    def tearDown(self):
        self._run.stop()
        super().tearDown()

    def test_not_a_human_refused_before_anything(self):  # G2
        self.task("t-a")
        with mock.patch.object(human, "human_terminal", return_value=False):
            with self.assertRaises(human.NotHuman):
                autorevert.revert("t-a", self.root)

    def test_not_merged_no_commit_local_or_reverted_refused(self):  # G3
        self.task("t-run", status=Status.NEEDS_HUMAN)
        self.task("t-nocommit", merge_commit=None)
        self.task("t-local", pr=None)
        self.task("t-done")
        events.append("t-done", "reverted", pr="https://github.com/o/r/pull/2", commit="abc")
        with mock.patch.object(human, "human_terminal", return_value=True):
            for tid, why in (("t-run", "not merged"), ("t-nocommit", "no merge commit"),
                             ("t-local", "merged locally"), ("t-done", "already reverted")):
                with self.subTest(tid=tid), self.assertRaises(SystemExit) as cm:
                    autorevert.revert(tid, self.root)
                self.assertIn(why, str(cm.exception.code))

    def test_cli_refusal_on_stderr_with_exit_2(self):
        self.task("t-a")
        err = io.StringIO()
        with redirect_stderr(err), mock.patch.object(human, "human_terminal", return_value=False):
            self.assertEqual(cli.main(["revert", "t-a"]), 2)
        self.assertIn("Cannot revert", err.getvalue())


class RevertTest(StateMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.origin = self.root / "origin.git"
        self.repo = self.root / "repo"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.repo)], check=True, capture_output=True)
        git(self.repo, "config", "user.name", "t")
        git(self.repo, "config", "user.email", "t@x")
        git(self.repo, "symbolic-ref", "HEAD", "refs/heads/main")
        (self.repo / "a.txt").write_text("a\n")
        git(self.repo, "add", "a.txt")
        git(self.repo, "commit", "-q", "-m", "a")
        self.before = git(self.repo, "rev-parse", "HEAD^{tree}")
        bin_ = self.root / "bin"
        bin_.mkdir()
        gh = bin_ / "gh"
        gh.write_text(FAKE_GH.format(python=sys.executable))
        gh.chmod(0o755)
        self.log = self.root / "gh.log"
        self._path = mock.patch.dict(os.environ, {"PATH": f"{bin_}{os.pathsep}{os.environ['PATH']}",
                                                  "FAKE_GH_LOG": str(self.log)})
        self._path.start()
        self._human = mock.patch.object(human, "human_terminal", return_value=True)
        self._human.start()

    def tearDown(self):
        self._human.stop()
        self._path.stop()
        super().tearDown()

    def land(self, two_parents: bool) -> str:
        if two_parents:
            git(self.repo, "checkout", "-q", "-b", "feature")
        (self.repo / "b.txt").write_text("b\n")
        git(self.repo, "add", "b.txt")
        git(self.repo, "commit", "-q", "-m", "b")
        if two_parents:
            git(self.repo, "checkout", "-q", "main")
            git(self.repo, "merge", "-q", "--no-ff", "-m", "merge", "feature")
        git(self.repo, "push", "-q", "origin", "main")
        return git(self.repo, "rev-parse", "HEAD")

    def check_revert(self, two_parents: bool):  # G4, G6
        commit = self.land(two_parents)
        t = self.task("t-a", repo=self.repo, merge_commit=commit)
        url = autorevert.revert("t-a", self.repo)
        self.assertEqual(url, "https://github.com/o/r/pull/9")
        branch = f"revert/{t.short}"
        head = git(self.origin, "rev-parse", f"refs/heads/{branch}")
        self.assertEqual(git(self.origin, "rev-parse", f"{head}^"), commit)
        self.assertEqual(git(self.origin, "rev-parse", f"{head}^{{tree}}"), self.before)
        calls = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual(len(calls), 2)
        create, merge = calls
        self.assertEqual(create[:2], ["pr", "create"])
        self.assertEqual(create[create.index("--base") + 1], "main")
        self.assertEqual(create[create.index("--head") + 1], branch)
        self.assertEqual(create[create.index("--title") + 1], "Revert: title t-a")
        self.assertTrue(create[create.index("--body") + 1].strip())
        self.assertEqual(merge, ["pr", "merge", url, "--merge", "--author-email", "t@x"])
        reverted = [e for e in events.for_task("t-a") if e.type == "reverted"]
        self.assertEqual([e.payload["pr"] for e in reverted], [url])
        self.assertEqual(git(self.repo, "worktree", "list").count("\n"), 0)  # the temporary worktree is gone
        with self.assertRaises(SystemExit) as cm:
            autorevert.revert("t-a", self.repo)
        self.assertIn("already reverted", str(cm.exception.code))

    def test_reverts_a_merge_commit(self):
        self.check_revert(two_parents=True)

    def test_reverts_a_squash_commit(self):
        self.check_revert(two_parents=False)

    def test_revert_uses_configured_commit_email(self):
        settings.set_user({"commit_name": "Ann", "commit_email": "ann@example.com"})
        commit = self.land(two_parents=False)
        t = self.task("t-b", repo=self.repo, merge_commit=commit)
        url = autorevert.revert("t-b", self.repo)
        calls = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual(calls[1], ["pr", "merge", url, "--merge", "--author-email", "ann@example.com"])
        self.assertEqual(git(self.origin, "log", "-1", "--format=%ae", f"refs/heads/revert/{t.short}"),
                         "ann@example.com")

    def test_failing_gh_records_nothing(self):
        commit = self.land(two_parents=False)
        self.task("t-a", repo=self.repo, merge_commit=commit)
        (self.root / "bin" / "gh").write_text("#!/bin/sh\necho boom >&2\nexit 1\n")
        with self.assertRaises(SystemExit) as cm:
            autorevert.revert("t-a", self.repo)
        self.assertIn("boom", str(cm.exception.code))
        self.assertFalse([e for e in events.for_task("t-a") if e.type == "reverted"])


if __name__ == "__main__":
    unittest.main()
