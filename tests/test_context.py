"""Every role gets the roadmap step and the person's decisions with its task (roadmap process/S4, S6)."""

import json
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
from agentkit import agents, spec as specmod  # noqa: E402
from test_task import RepoFixture  # noqa: E402

DECISION = ("---\nid: D-0001\ndate: 2026-12-10\narea: chat\nstatus: active\nbuilt: none\n---\n"
            "MARKER-DECISION bare ageha opens the chat.\n")
OPEN = ("---\nid: D-0002\ndate: 2026-12-10\narea: pipeline\nstatus: open\nbuilt: none\n---\n"
        "MARKER-OPEN which database?\n")
OTHER_AREA = ("---\nid: D-0003\ndate: 2026-12-10\narea: models\nstatus: active\nbuilt: none\n---\n"
              "MARKER-MODELS limits belong to models.\n")
ROADMAP = ("---\nname: demo\ngoal: MARKER-GOAL ship division.\n---\n## Steps\n\n### S1: Add div\nstatus: doing\n"
           "purpose: MARKER-PURPOSE callers can divide.\n")


class ContextReachesEveryRoleTest(RepoFixture):
    def setUp(self):
        super().setUp()
        (self.repo / "docs/decisions").mkdir(parents=True)
        (self.repo / "docs/decisions/D-0001.md").write_text(DECISION)
        (self.repo / "docs/decisions/D-0002.md").write_text(OPEN)
        (self.repo / "docs/decisions/D-0003.md").write_text(OTHER_AREA)
        (self.repo / "docs/roadmaps").mkdir(parents=True)
        (self.repo / "docs/roadmaps/demo.md").write_text(ROADMAP)
        self.git("add", "-A")
        self.git("commit", "-qm", "ledger")

    def use_spec(self, front: str):
        self.spec.write_text(self.spec.read_text().replace("---\n\n", front + "---\n\n", 1))

    def test_implementer_contract_and_reviewers_get_the_step_and_the_decisions(self):
        self.use_spec("roadmap: demo/S1\nareas: [chat, pipeline]\n")
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual(rc, 0, r)
        for kind in ("implement", "contract", "review"):
            prompt = (self.fake / f"prompt-{kind}-1.txt").read_text()
            with self.subTest(kind):
                self.assertIn("MARKER-GOAL", prompt)
                self.assertIn("MARKER-PURPOSE", prompt)
                self.assertIn("MARKER-DECISION", prompt)
                self.assertIn("MARKER-OPEN", prompt)
                self.assertNotIn("MARKER-MODELS", prompt)  # another area: not this task's context
        self.assertIn('basis "decision"', (self.fake / "prompt-review-1.txt").read_text())
        st = self.task_state(r)
        self.assertEqual(st["context"]["roadmap"], "demo/S1")
        self.assertEqual(st["context"]["decisions"], ["D-0001"])
        self.assertEqual(st["context"]["open_questions"], ["D-0002"])

    def test_without_areas_every_area_is_given(self):
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual(rc, 0, r)
        self.assertIn("MARKER-MODELS", (self.fake / "prompt-implement-1.txt").read_text())
        self.assertNotIn("MARKER-PURPOSE", (self.fake / "prompt-implement-1.txt").read_text())

    def test_a_decision_finding_blocks_only_with_a_given_decision_id(self):
        self.use_spec("areas: [chat]\n")
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        finding = {"severity": "blocking", "basis": "decision", "category": "decision", "summary": "adds a chat subcommand",
                   "evidence": "cli.py:3", "reproduction": "the chat subcommand runs", "guarantee": "D-0001"}
        self.script("review-1.json", json.dumps({"verdict": "request_changes", "findings": [finding], "previous": []}))
        self.script("implement-2.sh", "echo 'y = 2' >> calc.py\n")
        rc, r = self.run_task()
        st = self.task_state(r)
        self.assertEqual(st["rounds"][0]["review"]["verdict"], "request_changes")  # D-0001 was given: it blocks

    def test_an_invalid_decision_file_stops_before_any_model_runs(self):
        (self.repo / "docs/decisions/D-0004.md").write_text(DECISION.replace("D-0001", "D-0004").replace(
            "area: chat", "area: nope"))
        self.git("add", "-A")
        self.git("commit", "-qm", "broken ledger")
        rc, r = self.run_task()
        self.assertEqual(r["status"], "error", r)
        self.assertIn("area must be one of", r["message"])
        self.assertEqual((self.calls("contract"), self.calls("implement")), (0, 0))

    def test_an_extra_reviewer_s_decision_finding_blocks_too(self):
        self.use_spec("areas: [chat]\n")
        self.env["AGENTKIT_REVIEWERS"] = "codex"
        self.env["AGENTKIT_EXTRA_REVIEW_WHEN"] = "always"
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        finding = {"severity": "blocking", "basis": "decision", "category": "decision", "summary": "a chat subcommand",
                   "evidence": "cli.py:3", "reproduction": "the chat subcommand runs", "guarantee": "D-0001"}
        self.script("codex-review-1.json", json.dumps({"verdict": "request_changes", "findings": [finding],
                                                       "previous": []}))
        self.script("implement-2.sh", "echo 'y = 2' >> calc.py\n")
        rc, r = self.run_task()
        review = self.task_state(r)["rounds"][0]["review"]
        self.assertTrue(any(f.get("reviewer") == "codex" and f["severity"] == "blocking" for f in review["findings"]),
                        review)

    def test_an_unknown_roadmap_step_stops_before_any_model_runs(self):
        self.use_spec("roadmap: demo/S9\n")
        rc, r = self.run_task()
        self.assertEqual(r["status"], "error", r)
        self.assertIn("no step S9", r["message"])
        self.assertEqual(self.calls("contract"), 0)
        self.assertEqual(self.calls("implement"), 0)


class NormalizeDecisionFindingTest(unittest.TestCase):
    def finding(self, guarantee):
        return {"severity": "blocking", "basis": "decision", "category": "c", "summary": "s", "evidence": "e",
                "reproduction": "r", "guarantee": guarantee}

    def test_only_a_given_decision_id_blocks(self):
        for given, blocks in ((("D-0001",), True), (("D-0002",), False), ((), False)):
            out = agents.normalize_review({"verdict": "request_changes", "findings": [self.finding("D-0001")],
                                           "previous": []}, (), given)
            with self.subTest(given=given):
                self.assertEqual(out["findings"][0]["severity"] == "blocking", blocks)
                self.assertEqual(out["verdict"], "request_changes" if blocks else "approve")

    def test_prompt_paragraph_only_with_decisions(self):
        plain = agents.code_review_prompt("S", "b", "v", Path("/s"))
        self.assertNotIn('basis "decision"', plain)
        self.assertEqual(plain, agents.code_review_prompt("S", "b", "v", Path("/s"), context="", decision_ids=()))
        self.assertIn('basis "decision"', agents.code_review_prompt("S", "b", "v", Path("/s"), decision_ids=("D-0001",)))


class ContractDecisionConflictTest(unittest.TestCase):
    def issue(self, criterion):
        return {"agree": False, "issues": [{"kind": "decision_conflict", "criterion": criterion, "detail": "d"}]}

    def test_only_a_given_decision_or_a_step_purpose_blocks(self):
        cases = [(("D-0001",), False, "D-0001", True), (("D-0001",), False, "D-0009", False),
                 ((), True, "purpose", True), ((), False, "purpose", False)]
        for ids, has_roadmap, criterion, blocks in cases:
            with self.subTest(criterion=criterion, ids=ids, roadmap=has_roadmap):
                out = agents.normalize_contract(self.issue(criterion), ids, has_roadmap)
                self.assertEqual(out["agree"], not blocks)


class ConsultAndSpecTest(unittest.TestCase):
    def test_decision_conflict_is_a_consult_kind(self):
        line = 'CONSULT {"kind": "decision-conflict", "evidence": "spec adds a chat subcommand; D-0025", "proposal": "drop it"}'
        self.assertEqual(agents.parse_consult(line)["kind"], "decision-conflict")
        self.assertIn("decision-conflict", agents.IMPLEMENTER_PROMPT)

    def test_spec_front_matter_roadmap_and_areas(self):
        base = "---\ntitle: t\nallowed_paths: [a]\n{}---\nbody\n"
        s = specmod.parse(base.format("roadmap: process/S5\nareas: [chat, review]\n"))
        self.assertEqual((s.roadmap, s.areas), ("process/S5", ("chat", "review")))
        self.assertEqual((specmod.parse(base.format("")).roadmap, specmod.parse(base.format("")).areas), ("", ()))
        for bad in ("roadmap: process\n", "roadmap: 3\n", "areas: [misc]\n", "areas: chat\n"):
            with self.subTest(bad), self.assertRaises(specmod.SpecError):
                specmod.parse(base.format(bad))


class IntentReviewTest(RepoFixture):
    """The intent review runs once, before the first code review; it stops the task only with evidence."""

    def redesign(self, **reason):
        r = {"kind": "off_purpose", "decision": "", "detail": "adds a parser instead of div", "evidence": "calc.py:3"}
        r.update(reason)
        return json.dumps({"verdict": "redesign", "reasons": [r]})

    def test_a_redesign_with_evidence_stops_before_the_code_review(self):
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        self.script("intent-1.json", self.redesign())
        rc, r = self.run_task()
        st = self.task_state(r)
        self.assertEqual((r["status"], st["stop_reason"]), ("escalated", "intent"), r)
        self.assertEqual(self.calls("review"), 0)
        self.assertIn("off_purpose", r["message"])
        self.assertIn("x = 1", Path(st["final_patch"]).read_text())  # the work is kept

    def test_a_redesign_without_evidence_or_with_an_unknown_decision_proceeds(self):
        for reason in ({"evidence": ""}, {"kind": "decision_conflict", "decision": "D-0099"}):
            with self.subTest(reason=reason):
                self.setUp()
                self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
                self.script("intent-1.json", self.redesign(**reason))
                rc, r = self.run_task()
                self.assertEqual(rc, 0, r)
                st = self.task_state(r)
                self.assertEqual(st["rounds"][0]["intent"]["verdict"], "proceed")
                self.assertEqual(len(st["rounds"][0]["intent"]["advice"]), 1)

    def test_intent_runs_once_per_task(self):
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        self.script("review-1.json", json.dumps({"verdict": "request_changes", "previous": [], "findings": [
            {"severity": "blocking", "basis": "regression", "category": "c", "summary": "s", "evidence": "e",
             "reproduction": "r", "guarantee": ""}]}))
        self.script("implement-2.sh", "echo 'y = 2' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual(rc, 0, r)
        self.assertEqual(self.calls("intent"), 1)
        self.assertEqual(self.calls("review"), 2)


class InternalPrRecordTest(unittest.TestCase):
    def test_purpose_comes_first_in_the_pr_body_and_the_approval_screen(self):
        from agentkit import prrecord
        from agentkit.store import Status, Task
        from ageha import views
        t = Task(id="t1", repo="/r", base="main", base_sha="0" * 40, mode="local", title="Add div",
                 status=Status.NEEDS_HUMAN, implementer="impl", team={"reviewer": "rev"},
                 context={"roadmap": "demo/S1", "step": "S1: Add div", "purpose": "callers can divide",
                          "goal": "ship division", "decisions": ["D-0001"], "open_questions": ["D-0002"]},
                 rounds=[{"round": 1, "outcome": "approve", "intent": {"verdict": "proceed", "reasons": []}}])
        body = prrecord.render(t, "---\ntitle: x\n---\n## Goal\n\nDivide two\nnumbers.\n\n## Out of scope\n")
        self.assertLess(body.index("Purpose: callers can divide"), body.index("## Rounds"))
        self.assertIn("Decisions held to: D-0001", body)
        self.assertIn("Open questions (not decided): D-0002", body)
        self.assertIn("Divide two numbers.", body)
        self.assertIn("Intent review: proceed", body)
        summary = views.approval_summary(t)
        self.assertIn("Step: demo/S1 S1: Add div", summary)
        self.assertIn("Purpose: callers can divide", summary)
        self.assertEqual(prrecord.spec_goal("no goal here"), "")


if __name__ == "__main__":
    unittest.main()
