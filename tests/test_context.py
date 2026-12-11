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
                   "evidence": "cli.py:3", "reproduction": "ageha chat runs", "guarantee": "D-0001"}
        self.script("review-1.json", json.dumps({"verdict": "request_changes", "findings": [finding], "previous": []}))
        self.script("implement-2.sh", "echo 'y = 2' >> calc.py\n")
        rc, r = self.run_task()
        st = self.task_state(r)
        self.assertEqual(st["rounds"][0]["review"]["verdict"], "request_changes")  # D-0001 was given: it blocks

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


class ConsultAndSpecTest(unittest.TestCase):
    def test_decision_conflict_is_a_consult_kind(self):
        line = 'CONSULT {"kind": "decision-conflict", "evidence": "spec adds `ageha chat`; D-0025", "proposal": "drop it"}'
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


if __name__ == "__main__":
    unittest.main()
