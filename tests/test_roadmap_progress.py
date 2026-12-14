"""`ageha roadmap`: each step's progress derived from the task records (agentkit/roadmap.py progress, D-0065)."""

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
from agentkit import roadmap, store  # noqa: E402
from agentkit.store import Status, Task  # noqa: E402

ROADMAP = """---
name: demo
goal: Show progress.
---

### S1: First
status: todo
purpose: One.

### S2: Second
status: done
purpose: Two.

### S3: Third
status: todo
purpose: Three.
"""


def _spec(title: str, ref: str | None) -> str:
    line = f"roadmap: {ref}\n" if ref else ""
    return f"---\ntitle: {title}\n{line}allowed_paths:\n- a.py\n---\n\n## Goal\n\nX.\n"


class ProgressFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._old_root = store.ROOT
        store.ROOT = self.root / "agent-task"
        self.roadmaps = {"demo": roadmap.parse("demo.md", ROADMAP)}

    def tearDown(self):
        store.ROOT = self._old_root
        self.tmp.cleanup()

    def task(self, tid: str, status: Status, ref: str | None = "demo/S1", *, title: str | None = None,
             created: float = 100.0, pr_url: str | None = None, merge_commit: str | None = None,
             spec: bool = True) -> Task:
        t = Task(id=tid, repo="/repo", base="main", base_sha="deadbeef", mode="local", title=title or tid,
                 status=status, pr_url=pr_url, merge_commit=merge_commit, created=created)
        t.dir.mkdir(parents=True)
        if spec:
            (t.dir / "spec.md").write_text(_spec(t.title, ref))
        return t

    def row(self, tasks, step: str = "S1") -> dict:
        rows = roadmap.progress(self.roadmaps, tasks)
        self.assertEqual([r["step"] for r in rows], ["S1", "S2", "S3"])
        return next(r for r in rows if r["step"] == step)


class ProgressTest(ProgressFixture):
    def test_g1_merged_task_makes_todo_step_doing_with_its_pr(self):
        t = self.task("t1", Status.MERGED, pr_url="https://github.com/o/r/pull/92")
        r = self.row([t])
        self.assertEqual(r, {"roadmap": "demo", "step": "S1", "title": "First", "written": "todo",
                             "merged": ["92"], "running": [], "stopped": [], "derived": "doing"})

    def test_local_mode_merge_lists_its_commit_or_short_id(self):
        a = self.task("t1", Status.MERGED, merge_commit="abcdef0123456789")
        b = self.task("t2", Status.MERGED)
        r = self.row([a, b])
        self.assertEqual(r["merged"], sorted(["abcdef0", store.short_id("t2")]))
        self.assertEqual(r["derived"], "doing")

    def test_merged_sorted_pr_numbers_first_by_value_then_text(self):
        tasks = [self.task("t1", Status.MERGED, pr_url="https://x/pull/100"),
                 self.task("t2", Status.MERGED, merge_commit="ffff0000aaaa"),
                 self.task("t3", Status.MERGED, pr_url="https://x/pull/92"),
                 self.task("t4", Status.MERGED, merge_commit="0000ffffaaaa")]
        self.assertEqual(self.row(tasks)["merged"], ["92", "100", "0000fff", "ffff000"])

    def test_running_task_makes_step_doing(self):
        t = self.task("t1", Status.RUNNING)
        r = self.row([t])
        self.assertEqual((r["running"], r["derived"]), ([store.short_id("t1")], "doing"))

    def test_written_done_stays_done_and_unworked_step_keeps_written(self):
        rows = roadmap.progress(self.roadmaps, [])
        self.assertEqual([r["derived"] for r in rows], ["todo", "done", "todo"])

    def test_g2_stopped_task_superseded_by_later_merge_of_same_title_is_not_stopped(self):
        old = self.task("t1", Status.ESCALATED, title="Same", created=100.0)
        new = self.task("t2", Status.MERGED, title="Same", created=200.0, pr_url="https://x/pull/7")
        r = self.row([old, new])
        self.assertEqual((r["stopped"], r["merged"]), ([], ["7"]))

    def test_stopped_tasks_listed_when_not_superseded(self):
        tasks = [self.task("t1", Status.ESCALATED), self.task("t2", Status.CONTRACT_REJECTED),
                 self.task("t3", Status.ERROR),
                 self.task("t4", Status.ERROR, title="Same", created=300.0),
                 self.task("t5", Status.MERGED, title="Same", created=200.0, pr_url="https://x/pull/1")]
        r = self.row(tasks)
        self.assertEqual(r["stopped"], [store.short_id(i) for i in ("t1", "t2", "t3", "t4")])
        self.assertEqual(r["derived"], "doing")

    def test_g3_tasks_without_roadmap_or_unknown_step_or_spec_are_ignored(self):
        tasks = [self.task("t1", Status.MERGED, None, merge_commit="a" * 40),
                 self.task("t2", Status.MERGED, "demo/S9", merge_commit="b" * 40),
                 self.task("t3", Status.MERGED, "other/S1", merge_commit="c" * 40),
                 self.task("t4", Status.RUNNING, spec=False)]
        rows = roadmap.progress(self.roadmaps, tasks)
        self.assertTrue(all(not r["merged"] and not r["running"] and not r["stopped"] for r in rows))
        self.assertEqual([r["derived"] for r in rows], ["todo", "done", "todo"])

    def test_roadmap_as_first_front_matter_key_is_read(self):
        t = self.task("t1", Status.MERGED, pr_url="https://x/pull/4")
        (t.dir / "spec.md").write_text("---\nroadmap: demo/S1\ntitle: t1\nallowed_paths:\n- a.py\n---\n\nX.\n")
        self.assertEqual(self.row([t])["merged"], ["4"])

    def test_spec_without_front_matter_is_ignored(self):
        t = self.task("t1", Status.MERGED, pr_url="https://x/pull/4")
        (t.dir / "spec.md").write_text("# Notes\nroadmap: demo/S1\n---\nmore\n")
        self.assertEqual(self.row([t])["merged"], [])

    def test_lines_omit_empty_parts_and_prefix_only_pr_numbers(self):
        tasks = [self.task("t1", Status.MERGED, pr_url="https://x/pull/5"),
                 self.task("t2", Status.MERGED, merge_commit="abcdef0123"),
                 self.task("t3", Status.RUNNING, "demo/S3")]
        lines = roadmap.progress_lines(roadmap.progress(self.roadmaps, tasks))
        self.assertEqual(lines, [
            "demo/S1  doing  (todo)  First  merged: #5 abcdef0",
            "demo/S2  done  (done)  Second",
            f"demo/S3  doing  (todo)  Third  running: {store.short_id('t3')}",
        ])


class CliTest(ProgressFixture):
    def setUp(self):
        super().setUp()
        self.repo = self.root / "repo"
        (self.repo / "docs" / "roadmaps").mkdir(parents=True)
        (self.repo / "docs" / "roadmaps" / "demo.md").write_text(ROADMAP)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self._cwd = os.getcwd()
        os.chdir(self.repo)
        self.task("t1", Status.MERGED, pr_url="https://x/pull/3").save()

    def tearDown(self):
        os.chdir(self._cwd)
        super().tearDown()

    def run_cli(self, *args: str) -> str:
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.cmd_roadmap(list(args)), 0)
        return out.getvalue()

    def test_json(self):
        rows = json.loads(self.run_cli("--json"))
        self.assertEqual(rows[0]["merged"], ["3"])
        self.assertEqual(rows[0]["derived"], "doing")

    def test_text(self):
        self.assertEqual(self.run_cli().splitlines()[0], "demo/S1  doing  (todo)  First  merged: #3")

    def test_outside_a_git_repository_exits_2(self):
        outside = self.root / "outside"
        outside.mkdir()
        os.chdir(outside)
        err, out = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": str(self.root)}), \
                redirect_stderr(err), redirect_stdout(out):
            self.assertEqual(cli.cmd_roadmap([]), 2)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("git repository", err.getvalue())


if __name__ == "__main__":
    unittest.main()
