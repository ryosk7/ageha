"""Roadmap team/S5: spec review converges (out-of-scope scenarios never block), specs too big or in more than
one stage are refused before a task starts, and chief's own record is counted from those facts."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from agentkit import events, spec, store, tunables  # noqa: E402
from agentkit.agents import ARCHITECT_PROMPT, CONTRACT_FOLLOW_UP, CONTRACT_PROMPT  # noqa: E402
from test_task import AGENT_TASK, RepoFixture  # noqa: E402

HEAD = "---\ntitle: Add div\nallowed_paths:\n  - calc.py\n---\n\n"


def body(guarantees: int, lines: int, bullet: str = "-", extra: list[str] = ()) -> str:
    """A spec body of exactly `lines` lines with `guarantees` declared guarantees."""
    out = ["## Goal", "Callers can divide.", *extra, "", "## Guarantees"]
    out += [f"{bullet} G{n}: div case {n} holds." for n in range(1, guarantees + 1)]
    out += ["", "## Notes"]
    assert len(out) <= lines
    out += [f"note {n}" for n in range(lines - len(out))]
    return "\n".join(out) + "\n"


class PromptTest(unittest.TestCase):
    def test_the_contract_reviewer_treats_out_of_scope_scenarios_as_advice(self):  # G1, G10
        text = CONTRACT_PROMPT.format(brief="", spec="SPEC")
        self.assertIn('lists under "Out of scope", or that falls outside its\n"Input domain", is advice and never '
                      "blocking", text)
        self.assertIn('unless the Goal needs that case: then the scope declaration itself\nconflicts with the Goal, '
                      'and that is one blocking "decision_conflict" with criterion "purpose" that quotes the\n'
                      "scope line.", text)
        self.assertIn("Declaring a case out of scope resolves an issue unless the Goal needs that case.",
                      CONTRACT_FOLLOW_UP)

    def test_the_architect_never_answers_advice_with_guarantees(self):  # G1
        text = ARCHITECT_PROMPT.format(brief="", issues="I", spec="S")
        self.assertIn("Never answer advice by adding guarantees: at most one sentence about it goes into "
                      "`## Out of scope`.", text)
        self.assertIn("or by declaring a case out of scope (`## Out of scope`) when the Goal does not need it.", text)


class SizeProblemsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": self.tmp.name})  # starting values only
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_counts_limits_and_kinds(self):
        self.assertEqual(spec.size_problems(spec.parse(HEAD + body(12, 160))), [])
        problems = spec.size_problems(spec.parse(HEAD + body(13, 161)))
        self.assertEqual(problems, ["guarantees: 13 guarantees, limit 12", "lines: 161 body lines, limit 160"])
        self.assertEqual(spec.size_kinds(problems + ["guarantees removed: G1", "not a valid spec: x"]),
                         ["guarantees", "lines"])

    def test_every_guarantee_form_parse_knows_is_counted(self):  # G6
        for bullet in ("-", "*", "  *", "* **"):
            text = HEAD + body(13, 40).replace("- G", bullet + " G" if bullet != "* **" else "* **G")
            if bullet == "* **":
                text = text.replace(": div", "**: div")
            s = spec.parse(text)
            self.assertEqual(len(s.guarantees), 13, bullet)
            self.assertEqual(spec.size_problems(s), ["guarantees: 13 guarantees, limit 12"], bullet)

    def test_stage_headings_outside_fences(self):  # G7
        two = HEAD + body(6, 40, extra=["## Stage 1", "a", "### Phase 2: more", "b"])
        self.assertEqual(spec.size_problems(spec.parse(two)),
                         ["stages: 2 stage headings, limit 1; split into one task per stage"])
        one = HEAD + body(6, 40, extra=["## Stage 1", "a"])
        fenced = HEAD + body(6, 40, extra=["```", "## Stage 1", "## Stage 2", "```"])
        prose = HEAD + body(6, 40, extra=["# Stage 1", "##### Stage 2", "## Stages", "Stage 3 then stage 4."])
        for text in (one, fenced, prose):
            self.assertEqual(spec.size_problems(spec.parse(text)), [])

    def test_a_longer_fence_keeps_example_headings_inside(self):  # G7
        # a fence closes only with a run of at least the opening run's length: a four-backtick example may
        # quote stage headings and a nested ``` fence without any of it counting
        self.assertEqual(spec.stages("````\n## Stage 1\n````\n"), 0)
        self.assertEqual(spec.stages("````\n```\n## Stage 1\n## Stage 2\n```\n## Stage 3\n````\n"), 0)
        self.assertEqual(spec.stages("````\n## Stage 1\n````\n## Stage 2\n"), 1)
        four = HEAD + body(6, 40, extra=["````", "```", "## Stage 1", "## Stage 2", "```", "## Stage 3", "````"])
        self.assertEqual(spec.size_problems(spec.parse(four)), [])

    def test_the_limits_are_tunables(self):  # G5, G8
        for name, start, rail in (("spec_max_guarantees", 12, (3, 60)), ("spec_max_lines", 160, (40, 1000)),
                                  ("spec_max_stages", 1, (1, 5))):
            t = tunables.REGISTRY[name]
            self.assertEqual((t.start, t.rail), (start, rail))
        tunables.learn("spec_max_guarantees", 13, "specs with 13 guarantees converged in 6 of 6 cases", samples=6)
        self.assertEqual(spec.size_problems(spec.parse(HEAD + body(13, 40))), [])


class Events:
    def events(self, task_id):
        db = self.state / "events.db"
        if not db.exists():
            return []
        con = sqlite3.connect(db)
        try:
            rows = con.execute("SELECT type, payload FROM events WHERE task_id=? ORDER BY seq", (task_id,)).fetchall()
        finally:
            con.close()
        return [(t, json.loads(p)) for t, p in rows]

    def run_raw(self, *args):
        return subprocess.run([str(AGENT_TASK), *args], capture_output=True, text=True, env=self.env)

    def tasks(self):
        d = self.state / "tasks"
        return sorted(p.name for p in d.iterdir()) if d.is_dir() else []


class RefusedBeforeStartTest(RepoFixture, Events):
    def setUp(self):
        super().setUp()
        self.env["AGEHA_FACTS_DIR"] = str(Path(self.tmp.name) / "facts")  # the starting values of the limits
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")

    def refused(self, text, kinds, *needles):
        self.spec.write_text(text)
        before = len(self.events("chief"))
        p = self.run_raw("run", "-C", str(self.repo), "--mode", "local", str(self.spec))
        self.assertEqual(p.returncode, 2, p.stderr)
        for needle in needles:
            self.assertIn(needle, p.stderr)
        self.assertIn("split the spec into smaller tasks", p.stderr.lower())
        self.assertEqual(self.tasks(), [])  # no task directory, no task.json, no worktree
        self.assertFalse((self.state / "worktrees").exists())
        refused = self.events("chief")[before:]
        self.assertEqual([t for t, _ in refused], ["spec_refused"])  # G8: exactly one fact per refusal
        self.assertEqual(refused[0][1]["kinds"], kinds)
        self.assertEqual(refused[0][1]["title"], "Add div")
        self.assertEqual(self.calls("contract"), 0)

    def test_too_many_guarantees_or_lines_are_refused(self):  # G2, G6, G8
        self.refused(HEAD + body(13, 40), ["guarantees"], "13 guarantees, limit 12")
        self.refused(HEAD + body(13, 40, bullet="*"), ["guarantees"], "13 guarantees, limit 12")
        self.refused(HEAD + body(6, 161), ["lines"], "161 body lines, limit 160")
        self.refused(HEAD + body(13, 161), ["guarantees", "lines"], "limit 12", "limit 160")

    def test_more_than_one_stage_is_refused(self):  # G7, G8
        self.refused(HEAD + body(6, 40, extra=["## Stage 1", "a", "## Stage 2", "b"]), ["stages"],
                     "2 stage headings, limit 1", "split into one task per stage")

    def test_a_spec_within_the_limits_runs(self):  # G2
        self.spec.write_text(HEAD + body(12, 160))
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (0, "merged"), r)
        self.assertEqual(self.events("chief"), [])

    def test_one_stage_or_stages_in_a_fence_run(self):  # G7
        self.spec.write_text(HEAD + body(6, 40, extra=["## Stage 1", "a"]))
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (0, "merged"), r)
        self.spec.write_text(HEAD + body(6, 40, extra=["```", "## Stage 1", "## Stage 2", "```"]))
        self.script("implement-2.sh", "echo 'y = 2' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (0, "merged"), r)
        self.assertEqual(self.events("chief"), [])

    def test_stages_in_a_longer_fence_run(self):  # G7
        self.spec.write_text(HEAD + body(6, 40, extra=["````", "```", "## Stage 1", "## Stage 2", "```", "````"]))
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (0, "merged"), r)
        self.assertEqual(self.events("chief"), [])

    def test_over_budget_lets_it_through_and_records_why(self):  # G3, G7
        self.spec.write_text(HEAD + body(13, 40, extra=["## Stage 1", "## Stage 2"]))
        rc, r = self.run_task("--over-budget", "chief: one task on purpose")
        self.assertEqual((rc, r["status"]), (0, "merged"), r)
        (override,) = [p for t, p in self.events(r["task"]) if t == "budget_override"]
        self.assertEqual(override["reason"], "chief: one task on purpose")
        self.assertIn("guarantees: 13 guarantees, limit 12", override["spent"])
        self.assertIn("stages: 2 stage headings, limit 1", override["spent"])
        self.assertEqual(self.events("chief"), [])

    def test_resume_with_a_too_big_spec_is_refused_before_anything_changes(self):
        self.script("contract-1.json", json.dumps({"agree": False, "issues": [
            {"kind": "untestable", "criterion": "AC1", "quote": "Callers can divide.", "detail": "no command",
             "scenario": "a caller runs the spec's checks and none divides"}]}))
        self.spec.write_text(HEAD + body(6, 40))  # holds the quoted text, so the issue blocks
        rc, first = self.run_task()
        self.assertEqual(first["status"], "escalated", first)
        tasks = self.tasks()
        big = self.spec.parent / "big.md"
        big.write_text(HEAD + body(13, 40))
        p = self.run_raw("resume", first["task"], "--spec", str(big))
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn("13 guarantees, limit 12", p.stderr)
        self.assertEqual(self.tasks(), tasks)  # no new task
        self.assertEqual(json.loads(Path(first["state"]).read_text())["status"], "escalated")  # not superseded
        self.assertEqual([p["kinds"] for t, p in self.events("chief")], [["guarantees"]])


    def test_resume_with_the_task_s_own_spec_is_not_size_checked(self):
        # task.resume exempts a spec identical to the saved one (task._same_spec); the CLI pre-check must
        # mirror that, or a resume with its own spec is refused for a size the run already accepted
        self.script("contract-1.json", json.dumps({"agree": False, "issues": [
            {"kind": "untestable", "criterion": "AC1", "quote": "Callers can divide.", "detail": "no command",
             "scenario": "a caller runs the spec's checks and none divides"}]}))
        self.spec.write_text(HEAD + body(13, 40))  # over the guarantee limit on purpose
        rc, first = self.run_task("--over-budget", "chief: one task on purpose")
        self.assertEqual(first["status"], "escalated", first)
        same = self.spec.parent / "same.md"
        same.write_text(HEAD + body(13, 40))  # exactly the text of the task's saved spec
        p = self.run_raw("resume", first["task"], "--spec", str(same))
        self.assertEqual(p.returncode, 0, p.stderr)
        report = json.loads(p.stdout[p.stdout.index("{\n"):])
        self.assertEqual(report["status"], "merged")
        self.assertEqual(self.events("chief"), [])  # no spurious spec_refused for the resume


class AmendmentSizeTest(RepoFixture, Events):
    ISSUE = {"kind": "untestable", "criterion": "AC1", "quote": "Callers can divide.", "detail": "no command",
             "scenario": "a caller runs the spec's checks and none divides"}

    def setUp(self):
        super().setUp()
        self.env["AGEHA_FACTS_DIR"] = str(Path(self.tmp.name) / "facts")
        self.script("contract-1.json", json.dumps({"agree": False, "issues": [self.ISSUE]}))

    def amend(self, new_body):
        self.script("codex-architect-1.json", json.dumps(
            {"allowed_paths": ["calc.py"], "body": new_body, "answers": [{"id": "C1", "how": "amended"}]}))

    def refusal(self, r):
        (refused,) = [p for t, p in self.events(r["task"]) if t == "spec_amendment_refused"]
        return refused

    def test_an_amendment_past_the_guarantee_limit_is_refused(self):  # G4
        old = body(12, 40)
        self.spec.write_text(HEAD + old)
        self.amend(old.replace("## Notes", "- G13: one more.\n\n## Notes"))
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"], r["stop_reason"]), (4, "escalated", "contract_rejected"), r)
        self.assertIn("guarantees: 13 guarantees, limit 12", r["message"])
        refused = self.refusal(r)
        self.assertEqual(refused["kinds"], ["guarantees"])
        self.assertIn("guarantees: 13 guarantees, limit 12", refused["problems"])
        self.assertEqual(self.calls("implement"), 0)
        self.assertEqual((Path(r["state"]).parent / "spec.md").read_text(), HEAD + old)  # not adopted

    def test_an_amendment_adding_a_second_stage_is_refused_and_counted_as_multi_stage(self):  # G11
        old = body(6, 40, extra=["## Stage 1", "a"])
        self.spec.write_text(HEAD + old)
        self.amend(old.replace("## Notes", "## Stage 2\nb\n\n## Notes"))
        rc, r = self.run_task()
        self.assertEqual(r["status"], "escalated", r)
        self.assertEqual(self.refusal(r)["kinds"], ["stages"])
        with mock.patch.object(store, "ROOT", self.state):
            self.assertEqual(events.chief_record(), {"sent_back": 1, "too_big": 0, "multi_stage": 1})

    def test_an_amendment_refused_for_another_reason_has_no_kinds(self):  # G11
        old = body(6, 40)
        self.spec.write_text(HEAD + old)
        self.amend(old.replace("Callers can divide.", "Something else."))
        rc, r = self.run_task()
        self.assertEqual(r["status"], "escalated", r)
        self.assertEqual(self.refusal(r)["kinds"], [])
        with mock.patch.object(store, "ROOT", self.state):
            self.assertEqual(events.chief_record(), {"sent_back": 1, "too_big": 0, "multi_stage": 0})


class ChiefRecordTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state"
        self.root = mock.patch.object(store, "ROOT", self.state)
        self.root.start()

    def tearDown(self):
        self.root.stop()
        self.tmp.cleanup()

    def test_a_missing_log_gives_zeros(self):
        self.assertEqual(events.chief_record(), {"sent_back": 0, "too_big": 0, "multi_stage": 0})
        self.assertFalse(self.state.exists())

    def test_only_kinds_classify_a_refusal(self):  # G11
        events.append("T1", "spec_amendment_refused", revision=2, problems=["stages: 2 stage headings, limit 1"],
                      kinds=["stages"])
        self.assertEqual(events.chief_record(), {"sent_back": 0, "too_big": 0, "multi_stage": 1})
        events.append("T2", "spec_amendment_refused", revision=2, problems=["guarantees: 13 guarantees, limit 12"])
        events.append("T3", "spec_amendment_refused", revision=2, problems=["guarantees removed: G1"], kinds=[])
        self.assertEqual(events.chief_record(), {"sent_back": 0, "too_big": 0, "multi_stage": 1})
        events.append("chief", "spec_refused", title="t", problems=["x", "y"], kinds=["lines", "stages"])
        self.assertEqual(events.chief_record(), {"sent_back": 0, "too_big": 1, "multi_stage": 2})

    def test_sent_back_counts_tasks_not_passes(self):
        events.append("T1", "contract_reviewed", agree=False, issues=["a"])
        events.append("T1", "contract_reviewed", agree=False, issues=["a"])
        events.append("T2", "contract_reviewed", agree=True, issues=[])
        self.assertEqual(events.chief_record()["sent_back"], 1)

    def test_agent_task_stats_prints_the_record(self):  # G9
        events.append("T1", "contract_reviewed", agree=False, issues=["a"])
        events.append("chief", "spec_refused", title="a", problems=["lines: 161 body lines, limit 160"],
                      kinds=["lines"])
        events.append("chief", "spec_refused", title="b", problems=["stages: 2 stage headings, limit 1"],
                      kinds=["stages"])
        events.append("T2", "spec_amendment_refused", revision=2, problems=["guarantees: 13 guarantees, limit 12"],
                      kinds=["guarantees"])
        env = {**os.environ, "AGENTKIT_STATE_DIR": str(self.state), "AGEHA_REX": "0"}
        p = subprocess.run([str(AGENT_TASK), "stats"], capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("no finished tasks yet", p.stdout)  # printed even without finished tasks
        self.assertIn("chief: sent back 1, too big 2, multi-stage 1", p.stdout.splitlines())


if __name__ == "__main__":
    unittest.main()
