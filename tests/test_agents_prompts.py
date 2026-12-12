"""The system text each role's call carries: reviewers and the architect reply in English (D-0039)."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from agentkit import agents, fit, registry  # noqa: E402
from agentkit.runtimes import Reply  # noqa: E402

MODEL = registry.Model(name="fake", runtime="fake", family="fake")
SETTINGS = fit.CallSettings(thinking_budget=0, diff_limit=300, timeout_s=60)

REVIEW_REPLY = {"verdict": "approve", "findings": [], "previous": []}
CONTRACT_REPLY = {"agree": True, "issues": []}
INTENT_REPLY = {"verdict": "proceed", "reasons": []}
ARCHITECT_REPLY = {"allowed_paths": ["a.py"], "body": "## Goal\nx\n", "answers": []}


class SystemTextTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.log = self.dir / "log"
        self.requests = []
        patcher = mock.patch.object(agents.fit, "settings", return_value=SETTINGS)
        patcher.start()
        self.addCleanup(patcher.stop)

    def capture(self, structured):
        def fake_call(model, request):
            self.requests.append(request)
            return Reply(session_id=None, text="", structured=structured, log="")
        return mock.patch.object(agents, "call", side_effect=fake_call)

    def system(self) -> str:
        self.assertEqual(len(self.requests), 1)
        return self.requests[0].system

    def test_reviewer_role_has_english_requirement(self):  # G1
        self.assertIn(agents.ENGLISH_REPLIES, agents.REVIEWER_ROLE)
        self.assertIn("English", agents.ENGLISH_REPLIES)
        self.assertIn("person's language", agents.ENGLISH_REPLIES)
        self.assertIn("verbatim", agents.ENGLISH_REPLIES)

    def test_contract_review_system_is_english(self):  # G1
        with self.capture(CONTRACT_REPLY):
            agents.review_contract(MODEL, self.dir, "spec", self.log, self.dir)
        self.assertIn(agents.ENGLISH_REPLIES, self.system())
        self.assertIn("REVIEWER", self.system())

    def test_intent_review_system_is_english(self):  # G1
        with self.capture(INTENT_REPLY):
            agents.review_intent(MODEL, self.dir, "spec", "main", self.log, self.dir)
        self.assertIn(agents.ENGLISH_REPLIES, self.system())

    def test_code_review_system_is_english(self):  # G1
        with self.capture(REVIEW_REPLY):
            agents.review_code(MODEL, self.dir, "prompt", self.log, self.dir)
        self.assertIn(agents.ENGLISH_REPLIES, self.system())

    def test_architect_system_is_english(self):  # G2
        with self.capture(ARCHITECT_REPLY):
            agents.amend_spec(MODEL, self.dir, "spec", [], self.log, self.dir)
        system = self.system()
        self.assertIn(agents.ENGLISH_REPLIES, system)
        self.assertIn("ARCHITECT", system)
        self.assertNotIn("REVIEWER", system)
        self.assertEqual(system.count(agents.ENGLISH_REPLIES), 1)

    def test_architect_judge_call_without_system_gets_only_the_english_sentence(self):  # G2
        with self.capture(ARCHITECT_REPLY):
            agents.judge_call(MODEL, "architect", self.dir, "prompt", agents.ARCHITECT_SCHEMA, self.log, self.dir)
        self.assertEqual(self.system(), agents.ENGLISH_REPLIES)

    def test_architect_judge_call_appends_english_to_its_system(self):  # G2
        with self.capture(ARCHITECT_REPLY):
            agents.judge_call(MODEL, "architect", self.dir, "prompt", agents.ARCHITECT_SCHEMA, self.log, self.dir,
                              system="CUSTOM ARCHITECT TEXT")
        system = self.system()
        self.assertTrue(system.startswith("CUSTOM ARCHITECT TEXT"))
        self.assertTrue(system.endswith(agents.ENGLISH_REPLIES))

    def test_implementer_system_has_no_english_requirement(self):  # G3
        with self.capture(None):
            agents.implement(MODEL, self.dir, "prompt", self.log)
        system = self.system()
        self.assertNotIn(agents.ENGLISH_REPLIES, system)
        self.assertTrue(system.startswith(agents.IMPLEMENTER_PROMPT))


if __name__ == "__main__":
    unittest.main()
