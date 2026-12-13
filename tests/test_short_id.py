"""Roadmap process/S11 (D-0059): every task has a short id like a git short hash, accepted wherever a task id is."""

import io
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

from ageha import approval, cli, tui  # noqa: E402
from agentkit import events, queue, rexui, store, task  # noqa: E402
from agentkit import spec as specmod  # noqa: E402
from agentkit.store import Status, Task  # noqa: E402

SPEC = "---\ntitle: Add div\nallowed_paths:\n  - calc.py\n---\n\nAdd div(a, b).\n"
AMENDED = "---\ntitle: Amended spec with a distinctive title\nallowed_paths:\n  - calc.py\n---\n\nAdd div(a, b).\n"
DASHED = "---\ntitle: The dashed file's own title\nallowed_paths:\n  - calc.py\n---\n\nAdd div(a, b).\n"
LONG = "20261213-000750-the-round-loop-s-parts-become-na"
OTHER = "20250101-000000-other-task"


class StateFixture(unittest.TestCase):
    """A temp store.ROOT with hand-made tasks; nothing reaches the network or the real state dirs."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.state = self.base / "state"
        env = {"AGENTKIT_STATE_DIR": str(self.state), "AGEHA_FACTS_DIR": str(self.base / "facts"),
               "AGEHA_SETTINGS_DIR": str(self.base / "settings"), "AGEHA_REX": "0", "AGEHA_ONBOARDING": "0",
               "AGEHA_LANG": "en", "AGENTTRACE_ENV_FILE": "/dev/null"}
        self.env = mock.patch.dict(os.environ, env)
        self.env.start()
        for k in ("REX_BLOCK", "AGEHA_DETACHED", "AGEHA_REPORT", "AGEHA_CALLER_PID"):
            os.environ.pop(k, None)
        self.root = mock.patch.object(store, "ROOT", self.state)
        self.root.start()

    def tearDown(self):
        self.root.stop()
        self.env.stop()
        self.tmp.cleanup()

    def make(self, task_id: str, status: Status = Status.NEEDS_HUMAN, worktree: str = "", title: str = "Task title",
             spec: str = SPEC) -> Task:
        t = Task(id=task_id, repo=str(self.base / "repo"), base="main", base_sha="0" * 40, mode="local", title=title,
                 status=status, branch=f"agent/{task_id}", worktree=worktree, created=10.0)
        t.save()
        (t.dir / "spec.md").write_text(spec)
        return t

    def main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(list(argv))
        return rc, out.getvalue(), err.getvalue()


class ShortIdTest(StateFixture):
    def test_g1_seven_lowercase_hex_and_stable(self):
        s = store.short_id(LONG)
        self.assertRegex(s, r"^[0-9a-f]{7}$")
        self.assertEqual(s, store.short_id(LONG))
        self.assertEqual(s, "c6d554a")  # the first 7 hex characters of sha1(LONG)
        out = subprocess.run([sys.executable, "-c", f"from agentkit import store; print(store.short_id({LONG!r}))"],
                             capture_output=True, text=True, cwd=HERE.parent, check=True).stdout.strip()
        self.assertEqual(out, s)  # the same in another process (no salted hash)
        self.assertEqual(self.make(LONG).short, s)

    def test_g2_resolve_long_short_and_unique_prefixes(self):
        self.make(LONG)
        self.make(OTHER)
        s = store.short_id(LONG)
        for ref in (LONG, s, s[:4], "20261213", "2026"):
            with self.subTest(ref=ref):
                self.assertEqual(store.resolve(ref), LONG)

    def test_g2_exact_long_id_wins_over_a_longer_one(self):
        self.make("X")
        self.make("X-2")
        self.assertEqual(store.resolve("X"), "X")
        self.assertEqual(store.resolve("X-2"), "X-2")

    def test_g2_short_ref_and_unknown_ref_are_no_such_task(self):
        self.make(LONG)
        for ref in (LONG[:3], store.short_id(LONG)[:3], "zzzzzzz"):
            with self.subTest(ref=ref):
                with self.assertRaises(KeyError) as ctx:
                    store.resolve(ref)
                self.assertNotIsInstance(ctx.exception, store.AmbiguousId)
                self.assertEqual(ctx.exception.args[0], f"no such task: {ref}")

    def test_g2_a_directory_without_task_json_is_not_a_task(self):
        (self.state / "tasks" / "20261213-half-made").mkdir(parents=True)
        with self.assertRaises(KeyError):
            store.resolve("20261213-half-made")

    def test_g2_ambiguous_prefix_names_every_match(self):
        a, b = "20261213-000001-first", "20261213-000002-second"
        self.make(a)
        self.make(b)
        with self.assertRaises(store.AmbiguousId) as ctx:
            store.resolve("20261213")
        self.assertIsInstance(ctx.exception, KeyError)
        msg = ctx.exception.args[0]
        self.assertIn(f"{store.short_id(a)} {a}", msg)
        self.assertIn(f"{store.short_id(b)} {b}", msg)

    def test_g4_nothing_stored(self):
        t = self.make(LONG)
        self.assertNotIn(t.short, (t.dir / "task.json").read_text())
        self.assertEqual(sorted(p.name for p in (self.state / "tasks").iterdir()), [LONG])


class CliTest(StateFixture):
    """G3: the commands act on the same task with the short id as with the long id."""

    def setUp(self):
        super().setUp()
        self.t = self.make(LONG, worktree=str(self.base / "wt"))
        self.make(OTHER, title="Other")

    def test_discard(self):
        for ref in (self.t.short, self.t.short[:4], LONG):
            with self.subTest(ref=ref), mock.patch.object(task, "discard", return_value=0) as fake:
                rc, out, _ = self.main("discard", ref)
            self.assertEqual(rc, 0)
            fake.assert_called_once_with(LONG)
            self.assertEqual(out, f"Discarded: {LONG} (there were no changes to save)\n")  # the base text

    def test_discard_unknown_long_id_prints_todays_line(self):
        unknown = "20261213-999999-no-such-task"
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            expected_rc = cli.cmd_discard(unknown)
        rc, _, got = self.main("discard", unknown)
        self.assertEqual(rc, expected_rc)
        self.assertEqual(got, err.getvalue())
        self.assertIn(f"Cannot discard: 'no such task: {unknown}'", got)

    def test_status_detail(self):
        with mock.patch.object(task, "reconcile_stale", return_value=[]):
            outs = [self.main("status", ref) for ref in (self.t.short, LONG)]
        self.assertEqual(outs[0], outs[1])
        self.assertEqual(outs[0][0], 0)
        self.assertIn(self.t.title, outs[0][1])

    def test_history(self):
        events.append(LONG, "task_started", title="t")
        outs = [self.main("history", ref) for ref in (self.t.short, LONG)]
        self.assertEqual(outs[0], outs[1])
        self.assertEqual(outs[0][0], 0)
        self.assertNotIn("No events recorded", outs[0][1])

    def test_recheck_every_id(self):
        with mock.patch.object(task, "recheck", return_value=0) as fake:
            rc, _, _ = self.main("recheck", self.t.short, store.short_id(OTHER))
        self.assertEqual(rc, 0)
        self.assertEqual([c.args for c in fake.call_args_list], [(LONG,), (OTHER,)])

    def test_approve_and_watch_receive_the_long_id(self):
        with mock.patch.object(approval, "review", return_value=0) as fake:
            self.assertEqual(self.main("approve", self.t.short)[0], 0)
        self.assertEqual(fake.call_args.args[0], LONG)
        with mock.patch.object(tui, "watch", return_value=0) as fake:
            self.assertEqual(self.main("watch", "--once", self.t.short, "--feed")[0], 0)
        fake.assert_called_once_with(LONG, feed=True, once=True)

    def test_unknown_id_reaches_the_command_as_typed(self):
        with mock.patch.object(task, "recheck", return_value=0) as fake:
            self.main("recheck", "nosuch")
        fake.assert_called_once_with("nosuch")
        with mock.patch.object(approval, "review", return_value=0) as fake:
            self.main("approve", "nosuch")
        self.assertEqual(fake.call_args.args[0], "nosuch")

    def test_help_wins_over_an_ambiguous_id_for_discard_and_resume(self):
        self.make("20261213-000001-first")
        for argv in (["resume", "2026", "--help"], ["resume", "-h", "2026"], ["discard", "2026", "--help"],
                     ["discard", "2026", "--he"], ["resume", "2026", "--he"], ["resume", "--h", "2026"],
                     ["discard", "--hel", "2026"]):
            with self.subTest(argv=argv), mock.patch.object(task, "resume") as resume, \
                    mock.patch.object(task, "discard") as discard:
                with self.assertRaises(SystemExit) as ctx:
                    self.main(*argv)
                self.assertEqual(ctx.exception.code, 0)
                resume.assert_not_called()
                discard.assert_not_called()

    def test_resume_help_after_double_dash_is_the_id(self):
        with mock.patch.object(rexui, "available", return_value=False), \
                mock.patch.object(task, "resume", return_value=0) as fake:
            rc, _, _ = self.main("resume", "--", self.t.short)
        self.assertEqual(rc, 0)
        self.assertEqual(fake.call_args.args[0], LONG)

    def test_help_is_not_special_for_commands_without_a_parser(self):
        with mock.patch.object(task, "recheck", return_value=0) as fake:
            self.main("recheck", "--help", self.t.short)
        self.assertEqual([c.args for c in fake.call_args_list], [("--help",), (LONG,)])
        with mock.patch.object(approval, "review", return_value=0) as fake:
            self.main("approve", "--help")
        self.assertEqual(fake.call_args.args[0], "--help")

    def test_ambiguous_id_is_refused_with_every_match(self):
        self.make("20261213-000001-first")
        for cmd in ("discard", "status", "history", "recheck", "approve", "watch", "resume"):
            with self.subTest(cmd=cmd), mock.patch.object(task, "discard") as discard, \
                    mock.patch.object(task, "recheck") as recheck, mock.patch.object(task, "resume") as resume, \
                    mock.patch.object(approval, "review") as review, mock.patch.object(tui, "watch") as watch:
                rc, _, err = self.main(cmd, "20261213")
                self.assertEqual(rc, 2)
                self.assertIn("ambiguous task id 20261213", err)
                self.assertIn(f"{self.t.short} {LONG}", err)
                for fake in (discard, recheck, resume, review, watch):
                    fake.assert_not_called()


class ResumeTest(StateFixture):
    """`ageha resume` resolves only the id; every option and its value reach agent-task resume as typed."""

    def setUp(self):
        super().setUp()
        self.t = self.make(LONG)
        self.cwd = os.getcwd()
        os.chdir(self.base)
        Path("amended.md").write_text(AMENDED)
        Path("-amended.md").write_text(DASHED)
        Path(self.t.short).write_text(DASHED)  # a spec file named like the id: never resolved as the id
        self.calls: list = []

    def tearDown(self):
        os.chdir(self.cwd)
        super().tearDown()

    def resume(self, *argv):
        def fake(task_id, spec, over_budget=""):
            self.calls.append((task_id, spec, over_budget))
            return 7
        with mock.patch.object(task, "resume", side_effect=fake), \
                mock.patch.object(rexui, "available", return_value=False):
            rc, _, err = self.main("resume", *argv)
        return rc, err

    def check(self, argv, spec_text, reason):
        self.calls.clear()
        rc, err = self.resume(*argv)
        self.assertEqual(rc, 7, err)
        self.assertEqual(len(self.calls), 1)
        tid, spec, over = self.calls[0]
        self.assertEqual(tid, LONG)
        self.assertEqual(spec, specmod.parse(spec_text) if spec_text else None)
        self.assertEqual(over, reason)

    def test_id_anywhere_and_every_option_form(self):
        s = self.t.short
        cases = [
            (["--spec", "amended.md", s], AMENDED, ""),
            ([s, "--spec", "amended.md"], AMENDED, ""),
            (["--over-budget", "REASON", s], None, "REASON"),
            (["--spec=amended.md", s], AMENDED, ""),
            (["--sp", "amended.md", s], AMENDED, ""),
            (["--spec", "amended.md", "--over-budget", "REASON", s], AMENDED, "REASON"),
            (["--", s], None, ""),
            (["--spec", "amended.md", "--", s], AMENDED, ""),
            (["--spec", s, s], DASHED, ""),
            ([s[:4]], None, ""),
            ([LONG], None, ""),
        ]
        for argv, spec_text, reason in cases:
            with self.subTest(argv=argv):
                self.check(argv, spec_text, reason)

    def test_values_that_start_with_a_dash(self):
        self.check(["--over-budget=--retry-after-review", self.t.short], None, "--retry-after-review")
        self.check(["--spec=-amended.md", self.t.short], DASHED, "")

    def test_unknown_id_reaches_resume_as_typed(self):
        rc, _ = self.resume("nosuch")
        self.assertEqual(rc, 7)
        self.assertEqual(self.calls, [("nosuch", None, "")])

    def test_background_argv_is_as_typed_with_the_long_id(self):
        with mock.patch.object(rexui, "available", return_value=True), \
                mock.patch.object(rexui, "handoff", return_value=rexui.Handoff(detached=False)), \
                mock.patch.object(rexui, "run_in_background", return_value=0) as bg, \
                mock.patch.object(task, "resume", side_effect=AssertionError("ran in the foreground")):
            rc = cli.main(["resume", "--spec", "amended.md", self.t.short])
        self.assertEqual(rc, 0)
        self.assertEqual(bg.call_args.args[0], ["resume", "--spec", "amended.md", LONG])


class QueueAfterTest(StateFixture):
    """--after takes a task's short id or prefix and stores the long id; queue-entry ids stay as given."""

    def setUp(self):
        super().setUp()
        self.repo = self.base / "repo"
        self.repo.mkdir()
        genv = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        for args in (["init", "-q", "-b", "main"], ["commit", "-q", "--allow-empty", "-m", "init"]):
            subprocess.run(["git", "-C", str(self.repo), *args], check=True, env=genv, capture_output=True)
        self.spec = self.base / "spec.md"
        self.spec.write_text(SPEC)
        self.t = self.make(LONG)

    def test_short_long_queue_entry_and_unknown(self):
        self.assertEqual(queue.add(self.spec, self.repo, after=[self.t.short])["after"], [LONG])
        self.assertEqual(queue.add(self.spec, self.repo, after=[LONG])["after"], [LONG])
        self.assertEqual(queue.add(self.spec, self.repo, after=["Q-1"])["after"], ["Q-1"])
        stored = {x["id"]: x["after"] for x in queue.entries()}
        self.assertEqual(stored, {"Q-1": [LONG], "Q-2": [LONG], "Q-3": ["Q-1"]})
        with self.assertRaises(queue.QueueError) as ctx:
            queue.add(self.spec, self.repo, after=["nosuch"])
        self.assertEqual(str(ctx.exception), "--after nosuch: no such task or queue entry")


class ApprovalCandidatesTest(StateFixture):
    def test_candidates_take_the_short_id(self):
        t = self.make(LONG)
        self.assertEqual([c.id for c in approval.candidates(t.short)], [LONG])
        self.assertEqual([c.id for c in approval.candidates(LONG)], [LONG])

    def test_a_reference_with_no_match_is_loaded_as_typed(self):
        self.make(LONG)
        self.assertEqual([c.id for c in approval.candidates("./" + LONG)], [LONG])

    def test_ambiguous_id_is_a_key_error(self):
        self.make("20261213-000001-first")
        self.make("20261213-000002-second")
        with self.assertRaises(store.AmbiguousId):
            approval.candidates("20261213")

    def test_unknown_id_is_a_key_error(self):
        with self.assertRaises(KeyError):
            approval.candidates("nosuch")


if __name__ == "__main__":
    unittest.main()
