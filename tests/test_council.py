"""ageha council through the real LangGraph graph (needs the `ageha setup` venv), with fake agents."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
from ageha import members, setup  # noqa: E402
from test_task import RepoFixture  # noqa: E402

VENV_PY = setup.venv_python()


class PromptTest(unittest.TestCase):
    def test_judge_sees_anonymized_answers_in_the_given_order(self):
        answers = {"claude": {"answer": "from-claude"}, "codex": {"answer": "from-codex"}}
        text = members.judge_prompt("Q?", answers, ["codex", "claude"])
        self.assertLess(text.index("from-codex"), text.index("from-claude"))
        self.assertIn("ANSWER A", text)
        self.assertNotIn("codex", text.replace("from-codex", ""))  # vendors are hidden

    def test_router_picks_council_members(self):
        from agentkit import registry
        self.assertEqual({a.name for a in registry.for_role("council")}, {"claude", "codex", "agy"})
        self.assertEqual(registry.for_role("council", allow_cloud=False), [])


@unittest.skipUnless(VENV_PY.is_file(), "run `ageha setup` to create the LangGraph venv")
class CouncilGraphTest(RepoFixture):
    def council(self, *args):
        env = {**self.env, "AGEHA_STATE_DIR": str(self.state / "ageha")}
        env.pop("AGEHA_IN_VENV", None)
        return subprocess.run([str(ROOT / "bin" / "ageha"), "council", *args], capture_output=True, text=True,
                              env=env, timeout=120)

    def test_members_answer_independently_and_the_judge_aggregates(self):
        p = self.council("Should we cap thinking?", "--members", "claude,codex,agy")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("結論", p.stdout)
        self.assertIn("do X", p.stdout)
        for vendor in ("codex", "agy"):
            prompt = (self.fake / f"{vendor}-prompt-1.txt").read_text()
            self.assertIn("Should we cap thinking?", prompt)
            self.assertNotIn("claude answer", prompt)  # members never see each other's answers
        judge = (self.fake / "prompt-judge-1.txt").read_text()
        self.assertIn("ANSWER C", judge)
        rid = p.stdout.split()[1]
        record = json.loads((self.state / "ageha" / "councils" / rid / "result.json").read_text())
        self.assertEqual(set(record["answers"]), {"claude", "codex", "agy"})

    def test_an_unavailable_member_does_not_sink_the_council(self):
        (self.fake / "agy-fail").write_text("")
        p = self.council("Q?", "--members", "claude,agy")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("agy: 回答なし", p.stdout)
        self.assertIn("結論", p.stdout)


if __name__ == "__main__":
    unittest.main()
