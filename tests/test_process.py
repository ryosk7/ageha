"""Keeping work moving (roadmap process S5, S7, S8, S9): every stop has an owner, redesign budgets are
enforced, a resumed task keeps the narrowed review, and the internal PR record exists for every task."""

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
from agentkit import decide, decisions  # noqa: E402
from test_task import AGENT_TASK, RepoFixture  # noqa: E402

ROADMAP = ("---\nname: demo\ngoal: Ship division.\n---\n## Steps\n\n### S1: Add div\nstatus: doing\n"
           "purpose: Callers can divide.\n")
BLOCKING = {"verdict": "request_changes", "previous": [], "findings": [
    {"severity": "blocking", "basis": "regression", "category": "c", "summary": "div breaks add", "evidence": "e",
     "reproduction": "python -c 'add(1,2)'", "guarantee": ""}]}


class OwnersTest(unittest.TestCase):
    def test_every_state_has_an_owner(self):
        self.assertEqual(set(decide.OWNERS), set(decide.NEXT_STEP_STATES))
        self.assertTrue(set(decide.OWNERS.values()) <= {"none", "person", "architect", "chief"})
        self.assertEqual(decide.assess("escalated", "consult", [], False).owner, "architect")
        self.assertEqual(decide.assess("needs_human", None, [], False).owner, "person")
        self.assertEqual(decide.assess("escalated", "timeout", [], False).owner, "chief")
        self.assertIn("rounds[-1].intent", decide.next_step("intent"))


class PipelineProcessTest(RepoFixture):
    def setUp(self):
        super().setUp()
        (self.repo / "docs/roadmaps").mkdir(parents=True)
        (self.repo / "docs/roadmaps/demo.md").write_text(ROADMAP)
        self.git("add", "-A")
        self.git("commit", "-qm", "roadmap")

    def on_step(self):
        self.spec.write_text(self.spec.read_text().replace("---\n\n", "roadmap: demo/S1\n---\n\n", 1))

    def run_raw(self, *args):
        return subprocess.run([str(AGENT_TASK), *args], capture_output=True, text=True, env=self.env)

    def events(self, task_id):
        con = sqlite3.connect(self.state / "events.db")
        return [(t, json.loads(p)) for t, p in con.execute(
            "SELECT type, payload FROM events WHERE task_id = ? ORDER BY seq", (task_id,))]

    def fail_once(self):
        """One task on the step that implements and stops without merging (an intent redesign)."""
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        self.script("intent-1.json", json.dumps({"verdict": "redesign", "reasons": [
            {"kind": "off_purpose", "decision": "", "detail": "not division", "evidence": "calc.py:3"}]}))
        rc, r = self.run_task()
        self.assertEqual(r["status"], "escalated", r)
        for f in self.fake.iterdir():  # the next run starts its call counts afresh
            f.unlink()
        return r

    def test_the_report_names_the_owner_and_writes_the_record(self):
        self.on_step()
        r = self.fail_once()
        self.assertEqual(r["owner"], "architect")
        record = Path(r["record"]).read_text()
        self.assertIn("Purpose: Callers can divide.", record)
        self.assertIn("Intent review: redesign; off_purpose: not division (calc.py:3)", record)

    def test_an_intent_stop_cannot_be_approved(self):
        r = self.fail_once()
        code = ("import sys; sys.path.insert(0, sys.argv[1]); from agentkit import task; "
                "task.approve(sys.argv[2])")
        p = subprocess.run([sys.executable, "-c", code, str(HERE.parent), r["task"]], capture_output=True, text=True,
                           env=self.env)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("before any code review", p.stderr)

    def test_the_redesign_budget_stops_a_third_try_unless_chief_says_why(self):
        self.on_step()
        self.fail_once()
        self.fail_once()  # the one redesign the step allows
        p = self.run_raw("run", "-C", str(self.repo), "--mode", "local", str(self.spec))
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("redesign budget spent", p.stderr)
        self.assertEqual(self.calls("contract"), 0)  # refused before any work
        self.script("implement-1.sh", "echo 'z = 3' >> calc.py\n")
        rc, r = self.run_task("--over-budget", "chief: cut the parser, keep div only")
        self.assertEqual(rc, 0, r)
        override = [p for t, p in self.events(r["task"]) if t == "budget_override"]
        self.assertEqual(override[0]["reason"], "chief: cut the parser, keep div only")

    def test_a_task_without_a_roadmap_step_has_no_budget(self):
        self.fail_once()
        self.fail_once()
        self.script("implement-1.sh", "echo 'z = 3' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual(rc, 0, r)

    def test_a_resumed_task_keeps_the_narrowed_review_and_the_intent(self):
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        self.script("review-1.json", json.dumps(BLOCKING))
        self.script("review-2.json", json.dumps(BLOCKING))
        self.script("review-3.json", json.dumps(BLOCKING))
        self.script("implement-2.sh", "echo 'y = 2' >> calc.py\n")
        self.script("implement-3.sh", "echo 'w = 4' >> calc.py\n")
        rc, first = self.run_task()
        self.assertEqual(first["status"], "escalated", first)
        for f in self.fake.iterdir():
            f.unlink()
        self.script("implement-1.sh", "echo 'v = 5' >> calc.py\n")
        p = self.run_raw("resume", first["task"])
        r = json.loads(p.stdout[p.stdout.index("{\n"):])
        self.assertEqual(r["status"], "merged", r)
        self.assertEqual(self.calls("intent"), 0)  # same spec: the purpose was already judged
        prompt = (self.fake / "prompt-review-1.txt").read_text()
        self.assertIn("THIS IS A FOLLOW-UP REVIEW", prompt)
        self.assertIn("div breaks add", prompt)

    def test_an_amended_spec_starts_a_fresh_review(self):
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        for n in (1, 2, 3):
            self.script(f"review-{n}.json", json.dumps(BLOCKING))
        self.script("implement-2.sh", "echo 'y = 2' >> calc.py\n")
        self.script("implement-3.sh", "echo 'w = 4' >> calc.py\n")
        rc, first = self.run_task()
        for f in self.fake.iterdir():
            f.unlink()
        amended = self.spec.parent / "amended.md"
        amended.write_text(self.spec.read_text() + "\nAlso keep add working.\n")
        self.script("implement-1.sh", "echo 'v = 5' >> calc.py\n")
        p = self.run_raw("resume", first["task"], "--spec", str(amended))
        r = json.loads(p.stdout[p.stdout.index("{\n"):])
        self.assertEqual(r["status"], "merged", r)
        self.assertEqual(self.calls("intent"), 1)
        self.assertNotIn("THIS IS A FOLLOW-UP REVIEW", (self.fake / "prompt-review-1.txt").read_text())

    def test_commits_by_the_intent_reviewer_are_undone(self):
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        self.script("intent-1.sh", "echo 'EVIL = 1' >> calc.py && git -c user.name=r -c user.email=r@example.invalid "
                                   "commit -qam reviewer\n")
        rc, r = self.run_task()
        self.assertEqual(rc, 0, r)
        self.assertNotIn("EVIL", (self.repo / "calc.py").read_text())
        self.assertIn("intent reviewer changed the worktree", self.task_state(r)["rounds"][0]["note"])

    def test_a_step_less_task_shows_its_spec_goal_on_the_approval_screen(self):
        from agentkit.store import Status, Task
        from ageha import views
        t = Task(id="t", repo="/r", base="main", base_sha="0" * 40, mode="local", title="x",
                 status=Status.NEEDS_HUMAN, context={"spec_goal": "Callers can divide two numbers."})
        self.assertIn("Spec goal: Callers can divide two numbers.", views.approval_summary(t))


class ContractDecisionIntegrationTest(RepoFixture):
    def test_a_contract_decision_conflict_naming_a_given_decision_rejects_the_spec(self):
        (self.repo / "docs/decisions").mkdir(parents=True)
        (self.repo / "docs/decisions/D-0001.md").write_text(
            "---\nid: D-0001\ndate: 2026-12-10\narea: chat\nstatus: active\nbuilt: none\n---\nNo chat subcommand.\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "ledger")
        self.spec.write_text(self.spec.read_text().replace("---\n\n", "areas: [chat]\n---\n\n", 1))
        self.script("contract-1.json", json.dumps({"agree": False, "issues": [
            {"kind": "decision_conflict", "criterion": "D-0001", "detail": "the spec adds a chat subcommand"}]}))
        rc, r = self.run_task()
        self.assertEqual(r["status"], "contract_rejected", r)


class StrictLedgerNamesTest(unittest.TestCase):
    def test_any_stray_file_is_an_error(self):
        good = "---\nid: D-0001\ndate: 2026-12-10\narea: chat\nstatus: active\nbuilt: none\n---\nx\n"
        for stray in ("D-0043.MD", "D-0043.md.bak", "D-0043", "D-0043.txt", "notes.md"):
            with self.subTest(stray), tempfile.TemporaryDirectory() as tmp:
                (Path(tmp) / "D-0001.md").write_text(good)
                (Path(tmp) / stray).write_text(good)
                with self.assertRaises(decisions.LedgerError):
                    decisions.load_dir(Path(tmp))


if __name__ == "__main__":
    unittest.main()
