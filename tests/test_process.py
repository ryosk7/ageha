"""Keeping work moving (roadmap process S5, S7, S8, S9): every stop has an owner, redesign budgets are
enforced, a resumed task keeps the narrowed review, and the internal PR record exists for every task."""

import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
from agentkit import decide, decisions  # noqa: E402
from test_task import AGENT_TASK, RepoFixture  # noqa: E402

ROADMAP = ("---\nname: demo\ngoal: Ship division.\n---\n## Steps\n\n### S1: Add div\nstatus: doing\n"
           "purpose: Callers can divide.\n" + "".join(f"\n### S{n}: Step {n}\nstatus: todo\npurpose: Part {n}.\n"
                                                       for n in (2, 3, 4)))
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
        # approved, but the base moved: handing it back is chief's job, not the person's
        a = decide.assess("needs_human", "rebase_conflict", [], False)
        self.assertEqual((a.owner, a.state), ("chief", "rebase_conflict"))
        self.assertIn("ageha resume", a.next_step)
        # other gate failures (such as uncommitted changes in the person's checkout) stay with the person
        self.assertEqual(decide.assess("needs_human", "gate_failure", [], False).owner, "person")


class PipelineProcessTest(RepoFixture):
    def setUp(self):
        super().setUp()
        (self.repo / "docs/roadmaps").mkdir(parents=True)
        (self.repo / "docs/roadmaps/demo.md").write_text(ROADMAP)
        self.git("add", "-A")
        self.git("commit", "-qm", "roadmap")

    def on_step(self, ref="demo/S1"):
        text = re.sub(r"roadmap: \S+\n", "", self.spec.read_text())
        self.spec.write_text(text.replace("---\n\n", f"roadmap: {ref}\n---\n\n", 1))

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

    def _env(self):
        return {k: v for k, v in self.env.items()
                if k.startswith(("AGENTKIT_", "AGEHA_", "GIT_", "FAKE_", "AGENTTRACE_"))}

    def test_an_intent_stop_cannot_be_approved(self):
        r = self.fail_once()
        from agentkit import human, store, task
        # A non-terminal caller (a bare subprocess) is refused at the human check before the intent check:
        # NotHuman, nothing is recorded, and the work is not touched
        code = ("import sys; sys.path.insert(0, sys.argv[1]); from agentkit import task; "
                "task.approve(sys.argv[2])")
        p = subprocess.run([sys.executable, "-c", code, str(HERE.parent), r["task"]], capture_output=True, text=True,
                           env=self.env)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("NotHuman", p.stderr)
        self.assertNotIn("approved", [t for t, _ in self.events(r["task"])])
        # Even a person at a terminal cannot approve an intent stop: the refusal is about the work, not the person.
        # The fixture's state dir must be applied in-process, or store.load reads the wrong store.
        with mock.patch.dict(os.environ, self._env()), mock.patch.object(human, "human_terminal", return_value=True):
            store.ROOT, old_root = self.state, store.ROOT
            try:
                with self.assertRaisesRegex(SystemExit, "before any code review"):
                    task.approve(r["task"])
            finally:
                store.ROOT = old_root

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

    def test_a_rebase_conflict_after_one_redesign_is_not_a_redesign(self):
        # one real redesign on the step, then a task whose base moves under it: the automatic resume that lets
        # the implementer resolve the conflict must not be refused by the budget
        self.on_step()
        self.fail_once()
        self.script("implement-1.sh", "printf 'def add(a, b):\\n    return a + b  # mine\\n' > calc.py\n"
                    f"printf 'def add(a, b):\\n    return b + a  # main\\n' > {self.repo}/calc.py\n"
                    f"git -C {self.repo} commit -qam 'main moved'\n")
        self.script("implement-2.sh", "grep -q '<<<<<<<' calc.py && "
                    "printf 'def add(a, b):\\n    return b + a  # main and mine\\n' > calc.py\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (0, "merged"), r)
        # and the step still has its one redesign: the conflicted task is not counted
        self.assertEqual(self.budget("demo/S1"), "")

    def test_the_conflict_resume_of_a_task_run_over_budget_is_not_refused(self):
        # chief let a third task run on the step (--over-budget); its base moves under it, and the in-process
        # resume that hands the conflict to the implementer is continuing that work, not a new redesign
        self.on_step()
        self.fail_once()
        self.fail_once()
        self.script("implement-1.sh", "printf 'def add(a, b):\\n    return a + b  # mine\\n' > calc.py\n"
                    f"printf 'def add(a, b):\\n    return b + a  # main\\n' > {self.repo}/calc.py\n"
                    f"git -C {self.repo} commit -qam 'main moved'\n")
        self.script("implement-2.sh", "grep -q '<<<<<<<' calc.py && "
                    "printf 'def add(a, b):\\n    return b + a  # main and mine\\n' > calc.py\n")
        rc, r = self.run_task("--over-budget", "chief: one more try, smaller")
        self.assertEqual((rc, r["status"]), (0, "merged"), r)

    def budget(self, ref):
        code = ("import sys; sys.path.insert(0, sys.argv[1]); from pathlib import Path; from agentkit import task; "
                "print(task.redesign_budget(Path(sys.argv[2]), sys.argv[3]))")
        p = subprocess.run([sys.executable, "-c", code, str(HERE.parent), str(self.repo), ref], capture_output=True,
                           text=True, env=self.env, check=True)
        return p.stdout.strip()

    def test_a_roadmap_allows_three_redesigns(self):
        for n in (1, 2, 3, 4):  # one failure on each of four steps: each step is within its own budget
            self.on_step(f"demo/S{n}")
            self.fail_once()
        self.on_step("demo/S1")
        p = self.run_raw("run", "-C", str(self.repo), "--mode", "local", str(self.spec))
        self.assertIn("roadmap demo has had 4 redesigns", p.stderr)

    def test_resume_over_budget_is_refused_before_anything_changes_even_without_the_roadmap_line(self):
        self.on_step()
        self.fail_once()
        second = self.fail_once()
        amended = self.spec.parent / "amended.md"
        amended.write_text(re.sub(r"roadmap: \S+\n", "", self.spec.read_text()))
        p = self.run_raw("resume", second["task"], "--spec", str(amended))
        self.assertIn("redesign budget spent", p.stderr)
        self.assertEqual(json.loads(Path(second["state"]).read_text())["status"], "escalated")  # not superseded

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
        carried = self.task_state(r)["context"]["carried_review"]
        self.assertIn(carried["head"], prompt)  # the narrowed diff starts at the carried work, not at the base

    def stop_with_open_findings(self):
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        for n in (1, 2, 3):
            self.script(f"review-{n}.json", json.dumps(BLOCKING))
        self.script("implement-2.sh", "echo 'y = 2' >> calc.py\n")
        self.script("implement-3.sh", "echo 'w = 4' >> calc.py\n")
        rc, first = self.run_task()
        self.assertEqual(first["status"], "escalated", first)
        for f in self.fake.iterdir():
            f.unlink()
        self.script("implement-1.sh", "echo 'v = 5' >> calc.py\n")
        return first

    def resume_and_review_prompt(self, first):
        p = self.run_raw("resume", first["task"])
        r = json.loads(p.stdout[p.stdout.index("{\n"):])
        self.assertEqual(r["status"], "merged", r)
        return (self.fake / "prompt-review-1.txt").read_text()

    def test_a_moved_base_starts_a_fresh_review(self):
        first = self.stop_with_open_findings()
        (self.repo / "other.py").write_text("z = 0\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "main moved")
        self.assertNotIn("THIS IS A FOLLOW-UP REVIEW", self.resume_and_review_prompt(first))

    def test_a_new_decision_on_the_base_means_the_intent_is_judged_again(self):
        first = self.stop_with_open_findings()
        (self.repo / "docs/decisions").mkdir(parents=True)
        (self.repo / "docs/decisions/D-0001.md").write_text(ENTRY.format(id="D-0001"))
        self.git("add", "-A")
        self.git("commit", "-qm", "a new decision")
        self.resume_and_review_prompt(first)
        self.assertEqual(self.calls("intent"), 1)

    def test_unreviewed_work_after_the_review_starts_a_fresh_review(self):
        first = self.stop_with_open_findings()
        wt = Path(json.loads(Path(first["state"]).read_text())["worktree"])
        (wt / "calc.py").write_text((wt / "calc.py").read_text() + "u = 6\n")
        self.git("commit", "-qam", "unreviewed", cwd=wt)
        self.assertNotIn("THIS IS A FOLLOW-UP REVIEW", self.resume_and_review_prompt(first))

    def test_the_resumed_implementer_is_told_why_the_intent_review_stopped_it(self):
        first = self.fail_once()
        amended = self.spec.parent / "amended.md"
        amended.write_text(self.spec.read_text() + "\nOnly division.\n")
        self.script("implement-1.sh", "echo 'v = 5' >> calc.py\n")
        self.run_raw("resume", first["task"], "--spec", str(amended))
        prompt = (self.fake / "prompt-implement-1.txt").read_text()
        self.assertIn("not the right change for the step", prompt)
        self.assertIn("off_purpose: not division (calc.py:3)", prompt)

    def test_the_local_merge_commit_opens_with_the_purpose(self):
        self.on_step()
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual(rc, 0, r)
        body = self.git("log", "-1", "--format=%B", "main")
        self.assertIn("Purpose: Callers can divide.", body)
        self.assertLess(body.index("Purpose:"), body.index("Implemented by"))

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
        self.assertIn("intent reviewer changed the worktree", self.task_state(r)["rounds"][0]["intent_note"])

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
            {"kind": "decision_conflict", "criterion": "D-0001", "quote": "Add div(a, b).",
             "detail": "the spec adds a chat subcommand"}]}))
        rc, r = self.run_task()  # the fake architect's default amendment is refused: the spec stops for a revision
        self.assertEqual((r["status"], r["stop_reason"]), ("escalated", "contract_rejected"), r)
        self.assertIn("D-0001", r["message"])


ENTRY = "---\nid: {id}\ndate: 2026-12-10\narea: chat\nstatus: active\nbuilt: none\n---\nx\n"


class StrictLedgerNamesTest(unittest.TestCase):
    def test_any_stray_file_is_an_error(self):
        for stray in ("D-0043.MD", "D-0043.md.bak", "D-0043", "D-0043.txt", "notes.md"):
            with self.subTest(stray), tempfile.TemporaryDirectory() as tmp:
                (Path(tmp) / "D-0001.md").write_text(ENTRY.format(id="D-0001"))
                (Path(tmp) / stray).write_text(ENTRY.format(id="D-0043"))  # would parse cleanly if loaded
                with self.assertRaisesRegex(decisions.LedgerError, "must be named after its id"):
                    decisions.load_dir(Path(tmp))

    def test_dotfiles_and_folders_are_not_entries_in_either_loader(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            d = repo / decisions.DIR
            (d / "drafts").mkdir(parents=True)
            (d / "drafts/x.md").write_text("draft\n")
            (d / ".gitkeep").write_text("")
            (d / "D-0001.md").write_text(ENTRY.format(id="D-0001"))
            env = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                   "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t", "PATH": os.environ["PATH"]}
            for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "x"]):
                subprocess.run(["git", "-C", tmp, *args], check=True, env=env)
            self.assertEqual([e.id for e in decisions.load_dir(d)], ["D-0001"])
            self.assertEqual([e.id for e in decisions.load_at(repo, "HEAD")], ["D-0001"])

    def test_a_personal_entry_never_lives_in_a_repository(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "P-0001.md").write_text(ENTRY.format(id="P-0001"))
            with self.assertRaisesRegex(decisions.LedgerError, "never in a repository"):
                decisions.load_dir(Path(tmp))
            self.assertEqual([e.id for e in decisions.load_dir(Path(tmp), personal=True)], ["P-0001"])

    def test_a_spec_citing_a_personal_decision_is_refused(self):
        from agentkit import spec
        with self.assertRaisesRegex(spec.SpecError, "personal decision"):
            spec.parse("---\ntitle: t\nallowed_paths: [a.py]\n---\n\n## Goal\n\nAs P-0002 says, report in X.\n")

    def test_a_link_is_not_a_decision(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "x").write_text(ENTRY.format(id="D-0001"))
            (Path(tmp) / "D-0001.md").symlink_to(Path(tmp) / "x")
            with self.assertRaisesRegex(decisions.LedgerError, "not a link"):
                decisions.load_dir(Path(tmp))

    def test_a_name_with_a_space_is_named_in_the_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            d = repo / decisions.DIR
            d.mkdir(parents=True)
            (d / "D-0001 copy.md").write_text(ENTRY.format(id="D-0001"))
            env = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                   "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t", "PATH": os.environ["PATH"]}
            for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "x"]):
                subprocess.run(["git", "-C", tmp, *args], check=True, env=env)
            with self.assertRaisesRegex(decisions.LedgerError, "D-0001 copy.md"):
                decisions.load_at(repo, "HEAD")


if __name__ == "__main__":
    unittest.main()
