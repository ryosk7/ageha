"""The ageha command: approval flow, status, history, progress view, dispatch."""

import io
import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from test_task import RepoFixture  # noqa: E402

AGEHA = HERE.parent / "bin" / "ageha"


class AgehaFixture(RepoFixture):
    """Runs tasks through the real pipeline with fakes, then drives ageha in-process against the same state."""

    def setUp(self):
        super().setUp()
        from agentkit import store
        self.store, self._root = store, store.ROOT
        store.ROOT = self.state
        self._env = mock.patch.dict(os.environ, {k: v for k, v in self.env.items()
                                                  if k.startswith(("AGENTKIT_", "AGEHA_", "GIT_", "FAKE_", "AGENTTRACE_"))})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self.store.ROOT = self._root
        super().tearDown()

    def waiting_task(self):
        n = self.calls("implement") + 1  # fake scripts are numbered per call
        self.script(f"implement-{n}.sh", "echo '# x' >> calc.py; echo 'x = 1' > other.py\n")  # other.py: not allowed
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (3, "needs_human"), r)
        return r["task"]

    def ageha(self, *args, ask=None, tty=True):
        from ageha import cli
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(cli, "human_terminal", return_value=tty):
            if args[0] == "approve":
                rc = cli.cmd_approve(args[1] if len(args) > 1 else None, ask=ask or (lambda _: "n"))
            else:
                rc = cli.main(list(args))
        return rc, out.getvalue()


class ApproveTest(AgehaFixture):
    def test_escalated_task_is_offered_with_a_warning_and_can_be_merged(self):
        from test_task import fail_review
        for n in (1, 2, 3):
            self.script(f"implement-{n}.sh", f"echo '# try {n}' >> calc.py\n")
            self.script(f"review-{n}.json", json.dumps(fail_review(1)))
        rc, r = self.run_task()
        self.assertEqual(r["status"], "escalated", r)
        prompts = []
        rc, out = self.ageha("approve", ask=lambda p: prompts.append(p) or "y")
        self.assertIn("レビューが通らずに止まりました", prompts[0])
        self.assertIn(f"ageha resume {r['task']}", prompts[0])
        self.assertIn("残っている重大な指摘", out)
        self.assertEqual(rc, 0, out)
        self.assertIn("# try", self.git("show", "main:calc.py"))

    def test_nothing_waiting(self):
        rc, out = self.ageha("approve")
        self.assertEqual(rc, 0)
        self.assertIn("承認待ちの変更はありません。", out)

    def test_summary_then_yes_merges(self):
        tid = self.waiting_task()
        prompts = []
        rc, out = self.ageha("approve", ask=lambda p: prompts.append(p) or "y")
        self.assertEqual(rc, 0, out)
        self.assertIn("人の承認が必要な理由", out)
        self.assertIn("other.py", out)
        self.assertEqual(len(prompts), 1)
        self.assertIn("[y/N/q]", prompts[0])
        self.assertEqual(self.store.load(tid).status.value, "merged")
        self.assertEqual(self.git("rev-list", "--count", "main"), "2")

    def test_default_answer_keeps_the_task_waiting(self):
        tid = self.waiting_task()
        rc, out = self.ageha("approve", ask=lambda _: "")
        self.assertEqual(rc, 0)
        self.assertIn("承認しませんでした", out)
        self.assertEqual(self.store.load(tid).status.value, "needs_human")

    def test_quit_stops_asking(self):
        self.waiting_task()
        self.waiting_task()
        asked = []
        rc, out = self.ageha("approve", ask=lambda p: asked.append(p) or "q")
        self.assertEqual(len(asked), 1)
        self.assertIn("終了します", out)

    def test_refused_without_a_person_at_a_terminal(self):
        self.waiting_task()
        rc, _ = self.ageha("approve", tty=False)
        self.assertEqual(rc, 2)

    def test_launcher_refuses_inside_an_agent(self):
        p = subprocess.run([str(AGEHA), "approve"], capture_output=True, text=True,
                           env={**self.env, "CLAUDECODE": "1"})
        self.assertEqual(p.returncode, 2)
        self.assertIn("エージェントからは承認できません", p.stderr)


class RecheckTest(AgehaFixture):
    def test_still_needing_a_human_keeps_waiting_and_nothing_merges(self):
        tid = self.waiting_task()
        rc, out = self.ageha("recheck")
        self.assertEqual(self.store.load(tid).status.value, "needs_human")
        self.assertIn("other.py", " ".join(self.store.load(tid).human_reasons))
        self.assertEqual(self.git("rev-list", "--count", "main"), "1")

    def test_a_reason_the_current_policy_dropped_lets_it_merge_without_approval(self):
        (self.repo / ".agent-policy.json").write_text('{"human_review": ["calc.py"]}')
        self.git("add", "-A")
        self.git("commit", "-qm", "policy: calc.py needs a human")
        self.script("implement-1.sh", "echo '# x' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual(r["status"], "needs_human", r)
        self.git("rm", "-q", ".agent-policy.json")
        self.git("commit", "-qm", "policy relaxed")
        rc, out = self.ageha("recheck", r["task"])
        t = self.store.load(r["task"])
        self.assertEqual((rc, t.status.value), (0, "merged"), out)
        self.assertNotIn("human-approved", t.message)
        self.assertIn("# x", self.git("show", "main:calc.py"))


class DiscardTest(AgehaFixture):
    """`ageha discard`: one Japanese line instead of the pipeline's JSON, saying where the work was kept."""

    def test_discard_says_where_the_work_went(self):
        tid = self.waiting_task()
        rc, out = self.ageha("discard", tid)
        self.assertEqual(rc, 0, out)
        self.assertTrue(out.strip().startswith(f"破棄しました: {tid}"), out)
        self.assertNotIn("{", out)  # the JSON report is not shown
        t = self.store.load(tid)
        self.assertEqual(t.status.value, "discarded")
        self.assertTrue(t.final_patch and t.final_patch.endswith("final.patch"), out)
        self.assertTrue(Path(t.final_patch).is_file())
        self.assertIn(t.final_patch, out)  # stdout says where the work was saved
        self.assertEqual(len(out.strip().splitlines()), 1)  # one line, not the JSON report

    def test_discard_without_changes_says_there_was_nothing_to_save(self):
        tid = self.waiting_task()
        t = self.store.load(tid)
        self.git("reset", "-q", "--hard", t.base_sha, cwd=Path(t.worktree))  # worktree matches the base
        rc, out = self.ageha("discard", tid)
        self.assertEqual(rc, 0, out)
        self.assertIn(f"破棄しました: {tid}", out)
        self.assertIn("保存する変更はありませんでした", out)
        self.assertNotIn("{", out)
        self.assertEqual(self.store.load(tid).status.value, "discarded")

    def test_discarding_twice_fails(self):
        tid = self.waiting_task()
        rc, _ = self.ageha("discard", tid)
        self.assertEqual(rc, 0)
        err = io.StringIO()
        with redirect_stderr(err):
            rc, out = self.ageha("discard", tid)
        self.assertEqual(rc, 2, out)
        self.assertIn("破棄できません:", err.getvalue())
        self.assertEqual(self.store.load(tid).status.value, "discarded")

    def test_discarding_an_unknown_task_fails(self):
        err = io.StringIO()
        with redirect_stderr(err):
            rc, _ = self.ageha("discard", "no-such-task")
        self.assertEqual(rc, 2)
        self.assertIn("破棄できません:", err.getvalue())

    def test_argument_errors_and_help_via_argparse(self):
        tid = self.waiting_task()
        p = subprocess.run([str(AGEHA), "discard", tid, "extra"], capture_output=True, text=True, env=self.env)
        self.assertEqual(p.returncode, 2, p.stderr)
        p = subprocess.run([str(AGEHA), "discard"], capture_output=True, text=True, env=self.env)
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertEqual(self.store.load(tid).status.value, "needs_human")  # the task is unchanged
        p = subprocess.run([str(AGEHA), "discard", "--help"], capture_output=True, text=True, env=self.env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("usage: ageha discard", p.stdout)


class StatusHistoryWatchTest(AgehaFixture):
    def test_status_lists_tasks_and_points_to_approve(self):
        tid = self.waiting_task()
        rc, out = self.ageha("status")
        self.assertIn(tid, out)
        self.assertIn("承認待ち", out)
        self.assertIn("ageha approve", out)
        rc, out = self.ageha("status", tid)
        self.assertIn("次の手", out)

    def test_status_repairs_a_stale_running_task(self):
        rc, r = self.run_task()
        f = self.state / "tasks" / r["task"] / "task.json"
        d = json.loads(f.read_text())
        d.update(status="running", pid=2 ** 22 + 4321)
        f.write_text(json.dumps(d))
        rc, out = self.ageha("status")
        self.assertIn("記録を直しました", out)
        self.assertEqual(self.store.load(r["task"]).stop_reason, "interrupted")

    def test_history_shows_the_recorded_steps(self):
        tid = self.waiting_task()
        rc, out = self.ageha("history", tid)
        for word in ("開始", "仕様のレビュー", "実装", "検証", "レビュー", "承認待ち"):
            self.assertIn(word, out)

    def test_watch_once(self):
        self.waiting_task()
        rc, out = self.ageha("watch", "--once")
        self.assertIn("実行中のタスクはありません", out)
        self.assertIn("承認待ち", out)

    def test_phase_of_a_running_task(self):
        from ageha import views
        from agentkit.store import Task
        t = Task(id="x", repo="/r", base="main", base_sha="s", mode="local", title="t")
        self.assertIn("仕様のレビュー中", views.phase(t))
        t.contract = {"agree": True}
        self.assertIn("ラウンド1: 実装担当（impl）が実装中", views.phase(t))
        t.rounds = [{"round": 1, "implementer_report": "r"}]
        self.assertIn("ラウンド1: 検証とレビュー中", views.phase(t))
        t.rounds[0]["outcome"] = "request_changes"
        self.assertIn("ラウンド2: 実装担当（impl）が実装中", views.phase(t))

    def test_window_of_block(self):
        from ageha.cli import window_of_block
        doc = json.dumps({"windows": [
            {"window_id": "window:a", "layers": [{"blocks": [{"block_id": "block:1"}]}]},
            {"window_id": "window:b", "layers": [{"blocks": [{"block_id": "block:2"}, {"block_id": "block:3"}]}]}]})
        self.assertEqual(window_of_block(doc, "block:3"), "window:b")
        self.assertIsNone(window_of_block(doc, "block:9"))
        self.assertIsNone(window_of_block("not json", "block:1"))

    def test_import_and_unknown_command(self):
        rc, out = self.ageha("import")
        self.assertIn("取り込みました", out)
        p = subprocess.run([str(AGEHA), "bogus"], capture_output=True, text=True, env=self.env)
        self.assertEqual(p.returncode, 2)


class ColumnAlignTest(unittest.TestCase):
    """`one_line` pads the status label by terminal display width, so ids line up under Japanese labels."""

    def _task(self, status, stop_reason=None, pid=None):
        from agentkit.store import Task
        return Task(id="task-1", repo="/r", base="main", base_sha="s", mode="local", title="t",
                    status=status, stop_reason=stop_reason, pid=pid)

    def test_display_width_counts_full_width_chars_as_two(self):
        from ageha import views
        self.assertEqual(views.display_width("abc"), 3)
        self.assertEqual(views.display_width("エラー"), 6)
        self.assertEqual(views.display_width("merge 済み"), 10)
        self.assertEqual(views.display_width("（）"), 4)

    def test_pad_fills_to_display_width(self):
        from ageha import views
        self.assertEqual(views.display_width(views.pad("エラー", 10)), 10)
        self.assertEqual(views.pad("abcdef", 3), "abcdef")

    def test_one_line_puts_the_id_at_the_same_display_column(self):
        from ageha import views
        from agentkit.store import Status
        labels = [("エラー", Status.ERROR, None, None),
                  ("merge 済み", Status.MERGED, None, None),
                  ("実行中（プロセスなし）", Status.RUNNING, None, 2 ** 22 + 4321),
                  ("打ち切り（指摘が減らない）", Status.ESCALATED, "no_progress", None)]
        columns = []
        for label, status, stop_reason, pid in labels:
            t = self._task(status, stop_reason, pid)
            self.assertEqual(views.status_label(t), label)
            line = views.one_line(t)
            columns.append(views.display_width(line[:line.index(t.id)]))
        self.assertEqual(len(set(columns)), 1, columns)
        self.assertEqual(columns[0], 34)  # 32 display columns of padded label + 2 spaces


if __name__ == "__main__":
    unittest.main()
