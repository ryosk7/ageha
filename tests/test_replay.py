"""agentkit/replay.py: replaying past reviews with a chosen model (D-0063)."""

import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentkit import agents, registry, replay, store  # noqa: E402

SPEC = """---
title: A task
allowed_paths:
  - a.txt
---

## Goal

Change a.txt.

## Guarantees

- G1: a.txt changes.
"""


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


def blocking(summary: str) -> dict:
    return {"verdict": "request_changes", "findings": [{"severity": "blocking", "summary": summary}]}


APPROVE = {"verdict": "approve", "findings": [{"severity": "minor", "summary": "style"}]}


class ReplayTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self._root = store.ROOT
        store.ROOT = base / "state"
        self.repo = base / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.email", "t@example.com")
        git(self.repo, "config", "user.name", "t")
        (self.repo / "a.txt").write_text("0\n")
        git(self.repo, "add", "a.txt")
        git(self.repo, "commit", "-qm", "base")
        self.base_sha = git(self.repo, "rev-parse", "HEAD")
        self.heads = []
        for n in (1, 2):
            (self.repo / "a.txt").write_text(f"{n}\n")
            git(self.repo, "commit", "-qam", f"c{n}")
            self.heads.append(git(self.repo, "rev-parse", "HEAD"))

    def tearDown(self):
        store.ROOT = self._root
        self.tmp.cleanup()

    def task(self, tid: str, status: store.Status, rounds: list[dict], spec: str = SPEC) -> store.Task:
        t = store.Task(id=tid, repo=str(self.repo), base="main", base_sha=self.base_sha, mode="local", title="A task",
                       status=status, rounds=rounds)
        t.save()
        (t.dir / "spec.md").write_text(spec)
        return t

    def worktrees(self) -> list[str]:
        return [ln for ln in git(self.repo, "worktree", "list", "--porcelain").splitlines()
                if ln.startswith("worktree ")]

    def standard_cases(self):
        self.task("20261201-000000-a", store.Status.MERGED, [
            {"head": self.heads[0], "verify_label": "make verify", "review": blocking("bug A")},
            {"head": self.heads[1], "verify_label": "make verify", "review": APPROVE},
        ])
        return replay.cases(10)

    def test_cases_finds_caught_and_clean(self):
        cs = self.standard_cases()
        self.assertEqual([(c.kind, c.round_index, c.head) for c in cs],
                         [("caught", 0, self.heads[0]), ("clean", 1, self.heads[1])])
        self.assertEqual(cs[0].past_blocking, ["bug A"])
        self.assertEqual(cs[0].verify_label, "make verify")
        self.assertEqual(cs[0].base_sha, self.base_sha)
        self.assertEqual(cs[1].past_blocking, [])

    def test_cases_newest_first_and_limited(self):
        for i in range(3):
            self.task(f"2026120{i + 1}-000000-t", store.Status.ESCALATED,
                      [{"head": self.heads[0], "review": blocking(f"bug {i}")}])
        cs = replay.cases(2)
        self.assertEqual([c.task_id for c in cs], ["20261203-000000-t", "20261202-000000-t"])

    def test_cases_skip_missing_head_bad_spec_and_unreviewed_rounds(self):  # G2
        self.task("20261201-000000-a", store.Status.ESCALATED, [{"head": "0" * 40, "review": blocking("x")}])
        self.task("20261202-000000-b", store.Status.ESCALATED, [{"head": self.heads[0], "review": blocking("y")}],
                  spec="not a spec")
        self.task("20261203-000000-c", store.Status.ESCALATED, [{"head": self.heads[0]}, {"verify_ok": False}])
        self.task("20261204-000000-d", store.Status.MERGED, [{"review": APPROVE}])  # older record without head
        self.task("20261205-000000-e", store.Status.DISCARDED, [{"head": self.heads[1], "review": APPROVE}])
        self.assertEqual(replay.cases(10), [])

    def test_run_counts_and_writes_lines(self):  # G1
        cs = self.standard_cases()
        out = Path(self.tmp.name) / "out" / "r.jsonl"
        seen = []

        def fake(model, wt, prompt, log, scratch, guarantees=(), decision_ids=()):
            self.assertTrue((wt / "a.txt").is_file())
            self.assertIn("A task", prompt)
            self.assertEqual(guarantees, ("G1",))
            head = git(wt, "rev-parse", "HEAD")
            return blocking("found it") if head == self.heads[0] else APPROVE

        with mock.patch.object(agents, "review_code", side_effect=fake):
            counts = replay.run(object(), cs, out, seen.append)
        self.assertEqual(counts, {"caught_blocked": 1, "caught_run": 1, "clean_blocked": 0, "clean_run": 1,
                                  "errors": 0})
        lines = [json.loads(x) for x in out.read_text().splitlines()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines, seen)
        for ln in lines:
            self.assertEqual(set(ln), {"kind", "task_id", "round", "past_blocking", "replay_blocking", "error",
                                       "seconds"})
        self.assertEqual((lines[0]["kind"], lines[0]["round"], lines[0]["past_blocking"],
                          lines[0]["replay_blocking"], lines[0]["error"]), ("caught", 0, ["bug A"], ["found it"], None))
        self.assertEqual((lines[1]["kind"], lines[1]["replay_blocking"]), ("clean", []))
        self.assertEqual(len(self.worktrees()), 1)

    def test_failing_call_is_recorded_and_run_goes_on(self):  # G2, G3
        cs = self.standard_cases()
        out = Path(self.tmp.name) / "r.jsonl"
        calls = []

        def fake(model, wt, *a, **k):
            calls.append(wt)
            if len(calls) == 1:
                raise agents.AgentError("limit reached", "unavailable")
            return APPROVE

        with mock.patch.object(agents, "review_code", side_effect=fake):
            counts = replay.run(object(), cs, out)
        self.assertEqual(counts, {"caught_blocked": 0, "caught_run": 0, "clean_blocked": 0, "clean_run": 1,
                                  "errors": 1})
        lines = [json.loads(x) for x in out.read_text().splitlines()]
        self.assertIn("limit reached", lines[0]["error"])
        self.assertIsNone(lines[1]["error"])
        self.assertEqual(len(self.worktrees()), 1)
        self.assertFalse(any(wt.exists() for wt in calls))

    def test_worktree_removed_when_review_raises_anything(self):  # G3
        cs = self.standard_cases()[:1]
        with mock.patch.object(agents, "review_code", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                replay.run(object(), cs, Path(self.tmp.name) / "r.jsonl")
        self.assertEqual(len(self.worktrees()), 1)

    def test_cli_unknown_model_exits_2(self):
        from ageha import cli
        err = io.StringIO()
        with mock.patch.object(registry, "load", return_value={"m1": object()}), redirect_stderr(err):
            self.assertEqual(cli.cmd_replay_review(["nope"]), 2)
        self.assertIn("unknown model nope", err.getvalue())

    def test_cli_writes_under_state_dir_and_prints_counts(self):
        from ageha import cli
        self.standard_cases()
        out = io.StringIO()
        with mock.patch.object(registry, "load", return_value={"m1": object()}), \
                mock.patch.object(agents, "review_code", return_value=APPROVE), redirect_stdout(out):
            self.assertEqual(cli.cmd_replay_review(["m1", "--limit", "1"]), 0)
        printed = out.getvalue().splitlines()
        path = Path(printed[0])
        self.assertEqual(path.parent, store.ROOT / "replay")
        self.assertTrue(path.name.startswith("m1-") and path.suffix == ".jsonl")
        self.assertEqual(len(path.read_text().splitlines()), 2)
        self.assertEqual(len(printed), 4)
        self.assertIn("caught cases blocked: 0/1", printed[-1])
        self.assertIn("clean cases blocked: 0/1", printed[-1])

    def test_cli_output_reaches_a_file_while_the_run_goes_on(self):
        from ageha import cli
        log = Path(self.tmp.name) / "stdout.log"
        seen = []

        def fake_run(model, cases, out, line):
            line({"kind": "caught", "task_id": "t1", "round": 0, "past_blocking": ["x"], "replay_blocking": [],
                  "error": None, "seconds": 1.0})
            seen.append((out, log.read_text()))
            return {"caught_blocked": 0, "caught_run": 1, "clean_blocked": 0, "clean_run": 0, "errors": 0}

        with open(log, "w") as f, redirect_stdout(f), \
                mock.patch.object(registry, "load", return_value={"m1": object()}), \
                mock.patch.object(replay, "cases", return_value=[]), \
                mock.patch.object(replay, "run", side_effect=fake_run):
            self.assertEqual(cli.cmd_replay_review(["m1"]), 0)
        out, text = seen[0]
        self.assertEqual(text.splitlines()[0], str(out))
        self.assertIn("t1 round 0: approved", text)


if __name__ == "__main__":
    unittest.main()
