"""agentkit/botwork.py and manager._bots (roadmap team/S14, D-0069): hired bots work the issues they own and run on
their triggers."""

import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentkit import agents, bots, botwork, improve, issues, manager, queue, store, task  # noqa: E402
from test_improve import SMALL  # noqa: E402

NOW = 2_000_000_000.0
DAY = 86400.0


def write_bot(base: Path, name: str, tools: str = "probe", owns: str = "[]", triggers: str = "[]") -> None:
    d = base / "bots" / name
    d.mkdir(parents=True)
    (d / "AGENTS.md").write_text(f"---\nname: {name}\ntitle: The {name}\nrole: custom\ntools: {tools}\n"
                                 f"owns: {owns}\ntriggers: {triggers}\n---\nYou are the {name}.\n", encoding="utf-8")


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.state, self.settings, self.repo = base / "state", base / "settings", base / "repo"
        self.architect = mock.Mock(name="architect")
        for p in (mock.patch.object(store, "ROOT", self.state),
                  mock.patch.dict(os.environ, {"AGEHA_SETTINGS_DIR": str(self.settings),
                                               "AGEHA_FACTS_DIR": str(base / "facts")}),
                  mock.patch.object(task, "_available_cast", return_value=mock.Mock(architect=self.architect)),
                  mock.patch.object(queue, "add", return_value={"id": "Q-7"})):
            p.start()
            self.addCleanup(p.stop)

    def answer(self, outcome: str, comment: str = "", spec: str = ""):
        p = mock.patch.object(agents, "judge_call",
                              return_value={"outcome": outcome, "comment": comment, "spec": spec})
        self.addCleanup(p.stop)
        return p.start()

    def editor(self, **kw) -> bots.Bot:
        write_bot(self.settings, "editor", **{"owns": "[docs_load]", "triggers": "[weekly]", **kw})
        return bots.load("editor")

    def comments(self, id: str) -> list[str]:
        return [h["text"] for h in issues.get(id).history if h["what"] == "comment"]


class OutcomeTest(Fixture):
    # G2
    def test_done_closes_with_the_comment(self):
        i = issues.file("too long", "CLAUDE.md is over budget", "docs_load", "hr")
        call = self.answer("done", "cut 40 lines; load is 3k tokens")
        line = botwork.run(self.editor(), self.repo, NOW, issue=i)
        self.assertEqual(line, "done: cut 40 lines; load is 3k tokens")
        got = issues.get(i.id)
        self.assertEqual((got.state, got.owner), ("closed", "editor"))
        self.assertEqual(got.history[-1]["text"], "cut 40 lines; load is 3k tokens")
        args, kw = call.call_args
        self.assertEqual((args[0], args[1], args[4]), (self.architect, "architect", botwork.SCHEMA))
        self.assertIn("CLAUDE.md is over budget", args[3])
        self.assertIn(i.id, args[3])
        self.assertIn("needs_person", args[3])
        self.assertEqual(kw["system"], "You are the editor.")
        for path in (args[5], args[6]):
            self.assertTrue(Path(path).is_relative_to(self.state / "bots" / "editor" / i.id))

    def test_nothing_closes_saying_so(self):
        i = issues.file("t", "b", "docs_load", "hr")
        self.answer("nothing", "already fine")
        self.assertEqual(botwork.run(self.editor(), self.repo, NOW, issue=i), "nothing to do: already fine")
        got = issues.get(i.id)
        self.assertEqual((got.state, got.history[-1]["text"]), ("closed", "nothing to do: already fine"))

    def test_needs_person_stays_taken_with_a_comment(self):
        i = issues.file("t", "b", "docs_load", "hr")
        self.answer("needs_person", "approve dropping section 3")
        line = botwork.run(self.editor(), self.repo, NOW, issue=i)
        self.assertEqual(line, "needs the person: approve dropping section 3")
        got = issues.get(i.id)
        self.assertEqual((got.state, got.owner), ("taken", "editor"))
        self.assertEqual(self.comments(i.id), [line])

    def test_spec_is_checked_and_queued(self):
        i = issues.file("t", "b", "docs_load", "hr")
        self.answer("spec", "a spec", SMALL)
        line = botwork.run(self.editor(), self.repo, NOW, issue=i)
        self.assertEqual(line, "queued Q-7: Make the flaky test deterministic")
        spec_md = self.state / "bots" / "editor" / i.id / "spec.md"
        self.assertEqual(spec_md.read_text(), SMALL)
        queue.add.assert_called_once_with(spec_md, self.repo)
        self.assertEqual(issues.get(i.id).state, "taken")
        self.assertEqual(self.comments(i.id), [line])

    def test_a_spec_with_acceptance_is_refused(self):
        i = issues.file("t", "b", "docs_load", "hr")
        self.answer("spec", "", SMALL.replace("allowed_paths:", 'acceptance: ["rm -rf ~"]\nallowed_paths:'))
        self.assertEqual(botwork.run(self.editor(), self.repo, NOW, issue=i), improve.REFUSED_ACCEPTANCE)
        queue.add.assert_not_called()

    def test_no_architect_leaves_the_issue_open_and_untaken(self):
        i = issues.file("t", "b", "docs_load", "hr")
        call = self.answer("done")
        task._available_cast.return_value = mock.Mock(architect=None)
        self.assertEqual(botwork.run(self.editor(), self.repo, NOW, issue=i), "no architect in service")
        call.assert_not_called()
        self.assertEqual((issues.get(i.id).state, issues.get(i.id).owner), ("open", ""))

    def test_a_model_failure_leaves_the_issue_open(self):
        i = issues.file("t", "b", "docs_load", "hr")
        with mock.patch.object(agents, "judge_call", side_effect=agents.AgentError("down", "unavailable")):
            line = botwork.run(self.editor(), self.repo, NOW, issue=i)
        self.assertTrue(line.startswith("model failed (unavailable)"), line)
        self.assertEqual(issues.get(i.id).state, "open")

    # G4
    def test_read_and_none_bots_are_called_read_only(self):
        for tools in ("read", "none"):
            with self.subTest(tools=tools), tempfile.TemporaryDirectory() as tmp, \
                    mock.patch.dict(os.environ, {"AGEHA_SETTINGS_DIR": tmp}):
                write_bot(Path(tmp), "reader", tools=tools, triggers="[daily]")
                judge = self.answer("nothing")
                reply = agents.Reply(None, "", {"outcome": "done", "comment": "ok", "spec": ""}, "")
                with mock.patch.object(agents, "call", return_value=reply) as call, \
                        mock.patch.object(botwork.fit, "settings",
                                          return_value=mock.Mock(thinking_budget=0, timeout_s=60)):
                    line = botwork.run(bots.load("reader"), self.repo, NOW, trigger="daily")
                self.assertEqual(line, "done: ok")
                judge.assert_not_called()
                req = call.call_args.args[1]
                self.assertEqual(req.access, "read")
                self.assertEqual(req.schema, botwork.SCHEMA)
                self.assertTrue(req.system.startswith("You are the reader."))
                self.assertIn("Scheduled run: daily", req.prompt)
                self.assertTrue(req.log.is_relative_to(self.state / "bots" / "reader" / "daily"))


class TriggerTest(Fixture):
    # G3
    def test_weekly_runs_once_then_not_within_seven_days_then_again(self):
        bot = self.editor()
        self.answer("nothing", "quiet week")
        self.assertTrue(botwork.due(bot, "weekly", NOW))
        self.assertEqual(botwork.run(bot, self.repo, NOW, trigger="weekly"), "nothing to do: quiet week")
        self.assertFalse(botwork.due(bot, "weekly", NOW + 7 * DAY - 1))
        self.assertTrue(botwork.due(bot, "weekly", NOW + 7 * DAY))
        self.assertEqual(issues.all(), [])

    def test_daily_is_due_again_after_a_day(self):
        bot = self.editor(triggers="[daily]")
        self.answer("nothing")
        botwork.run(bot, self.repo, NOW, trigger="daily")
        self.assertFalse(botwork.due(bot, "daily", NOW + DAY - 1))
        self.assertTrue(botwork.due(bot, "daily", NOW + DAY))

    def test_a_failed_scheduled_run_writes_no_stamp(self):
        bot = self.editor()
        with mock.patch.object(agents, "judge_call", side_effect=agents.AgentError("down", "unavailable")):
            botwork.run(bot, self.repo, NOW, trigger="weekly")
        self.assertTrue(botwork.due(bot, "weekly", NOW))


class ManagerBotsTest(Fixture):
    def setUp(self):
        super().setUp()
        p = mock.patch.object(manager.gitutil, "toplevel", return_value=self.repo)
        p.start()
        self.addCleanup(p.stop)

    def bots_sweep(self) -> list[str]:
        err = io.StringIO()
        with redirect_stderr(err):
            manager._bots(NOW)
        return err.getvalue().splitlines()

    # G1
    def test_an_owned_issue_goes_to_its_bot_and_improve_takes_the_unowned(self):
        self.editor()
        owned = issues.file("too long", "b", "docs_load", "hr")
        other = issues.file("flaky", "b", "flaky", "manager")
        with mock.patch.object(botwork, "run", return_value="done: x") as run:
            self.assertEqual(self.bots_sweep(), ["bot editor: done: x"])
        run.assert_called_once()
        self.assertEqual((run.call_args.args[0].name, run.call_args.kwargs["issue"].id), ("editor", owned.id))
        with mock.patch.object(agents, "judge_call",
                               return_value={"decision": "none", "spec": "", "reason": "no"}) as judge:
            improve.run(self.repo, NOW)
        self.assertIn(other.id, judge.call_args.args[3])
        self.assertEqual((issues.get(owned.id).state, issues.get(other.id).owner), ("open", "improve"))

    def test_improve_leaves_only_owned_issues_alone(self):
        self.editor()
        issues.file("too long", "b", "docs_load", "hr")
        with mock.patch.object(agents, "judge_call") as judge:
            self.assertEqual(improve.run(self.repo, NOW), "no open issue")
        judge.assert_not_called()

    def test_without_an_owned_issue_the_due_trigger_runs_once_per_sweep(self):
        self.editor(triggers="[\"event:docs_load\", weekly, daily]")
        with mock.patch.object(botwork, "run", return_value="nothing to do: x") as run:
            self.bots_sweep()
        run.assert_called_once()
        self.assertEqual((run.call_args.kwargs["issue"], run.call_args.kwargs["trigger"]), (None, "weekly"))

    def test_nothing_due_runs_nothing(self):
        self.editor(triggers="[\"event:docs_load\"]")
        with mock.patch.object(botwork, "run") as run:
            self.assertEqual(self.bots_sweep(), [])
        run.assert_not_called()
        manager.gitutil.toplevel.assert_not_called()

    # G5
    def test_a_failing_bot_is_one_line_and_the_next_bot_runs(self):
        write_bot(self.settings, "alpha", triggers="[daily]")
        write_bot(self.settings, "beta", triggers="[daily]")
        for exc in (RuntimeError("boom"), SystemExit("bad overlay")):
            with self.subTest(exc=exc), mock.patch.object(botwork, "run", side_effect=[exc, "done: y"]):
                self.assertEqual(self.bots_sweep(), [f"bot alpha failed: {type(exc).__name__}: {exc}",
                                                     "bot beta: done: y"])

    def test_the_sweep_runs_bots_before_improve_even_when_one_fails(self):
        order = []
        with mock.patch.object(manager, "_learn"), mock.patch.object(manager, "_recruit"), \
                mock.patch.object(manager.bots, "all", side_effect=RuntimeError("broken AGENTS.md")), \
                mock.patch.object(manager, "_improve", side_effect=lambda now: order.append("improve")), \
                redirect_stderr(io.StringIO()) as err:
            manager.sweep(NOW, act=True)
        self.assertEqual(order, ["improve"])
        self.assertEqual(err.getvalue(), "bots failed: RuntimeError: broken AGENTS.md\n")


if __name__ == "__main__":
    unittest.main()
