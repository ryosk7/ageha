"""Tests for japanese_gate.py. Run: python3 -m unittest discover -s ~/.config/agents/hooks"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import japanese_gate as g  # noqa: E402

HOOK = Path(__file__).with_name("japanese_gate.py")
JA_REPORT = ("実装しました。`agent-task run` で実装担当が実装し、独立したレビュアーが承認して main に merge されました。"
             "\n\n**Status**：Partially Verified（GitHub は未検証）")
EN_REPORT = "Implemented it. The implementer wrote the code, the reviewer approved, and it merged into main."


def transcript(*assistant_texts, tail_tool_use=False):
    f = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False, encoding="utf-8")
    f.write(json.dumps({"type": "user", "message": {"role": "user", "content": "やって"}}) + "\n")
    for t in assistant_texts:
        f.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": t}]}}) + "\n")
    if tail_tool_use:  # a later assistant entry without text must not hide the last text
        f.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash"}]}}) + "\n")
    f.close()
    return f.name


class DetectTest(unittest.TestCase):
    def test_japanese_with_technical_terms(self):
        self.assertTrue(g.is_japanese(JA_REPORT))

    def test_english(self):
        self.assertFalse(g.is_japanese(EN_REPORT))

    def test_code_and_paths_are_ignored(self):
        text = "次を実行してください。\n```\nagent-task approve 20261208-xyz --really-long-english-flag-name\n```\n" \
               "ログは /home/olares/.local/state/agent-task/tasks/ にあります。"
        self.assertTrue(g.is_japanese(text))

    def test_too_short_to_judge(self):
        self.assertTrue(g.is_japanese("OK"))
        self.assertTrue(g.is_japanese("`make verify`"))

    def test_mostly_english_with_a_japanese_word_is_not_japanese(self):
        self.assertFalse(g.is_japanese("The pipeline merged the change (完了) and all checks passed without issues."))


class DecideTest(unittest.TestCase):
    def tearDown(self):
        for p in getattr(self, "paths", []):
            os.unlink(p)

    def stop(self, *texts, env=None, active=False, **kw):
        p = transcript(*texts, **kw)
        self.paths = getattr(self, "paths", []) + [p]
        return g.decide({"hook_event_name": "Stop", "transcript_path": p, "stop_hook_active": active}, env or {})

    def test_stop_blocks_english_report(self):
        self.assertEqual(self.stop(EN_REPORT)["decision"], "block")

    def test_stop_allows_japanese_report(self):
        self.assertIsNone(self.stop(JA_REPORT))

    def test_only_the_last_text_counts(self):
        self.assertIsNone(self.stop(EN_REPORT, JA_REPORT, tail_tool_use=True))
        self.assertEqual(self.stop(JA_REPORT, EN_REPORT)["decision"], "block")

    def test_no_loop(self):
        self.assertIsNone(self.stop(EN_REPORT, active=True))

    def test_agent_task_subprocess_exempt(self):
        self.assertIsNone(self.stop(EN_REPORT, env={"AGENT_TO_AGENT": "1"}))

    def test_last_assistant_message_field_preferred(self):
        out = g.decide({"hook_event_name": "Stop", "last_assistant_message": EN_REPORT}, {})
        self.assertEqual(out["decision"], "block")

    def test_ask_user_question(self):
        en = {"questions": [{"question": "Which merge target should the pipeline use for GitHub repositories?",
                             "options": [{"label": "PR with CI", "description": "Open a PR and wait for CI"}]}]}
        ja = {"questions": [{"question": "GitHub のリポジトリでは、どの merge 方法にしますか？",
                             "options": [{"label": "PR と CI", "description": "PR を作り、CI が通ったら merge"}]}]}
        out = g.decide({"hook_event_name": "PreToolUse", "tool_name": "AskUserQuestion", "tool_input": en}, {})
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIsNone(g.decide({"hook_event_name": "PreToolUse", "tool_name": "AskUserQuestion", "tool_input": ja}, {}))

    def test_exit_plan_mode(self):
        out = g.decide({"hook_event_name": "PreToolUse", "tool_name": "ExitPlanMode",
                        "tool_input": {"plan": "1. Add the hook. 2. Register it in settings. 3. Test it end to end."}}, {})
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_other_tools_ignored(self):
        self.assertIsNone(g.decide({"hook_event_name": "PreToolUse", "tool_name": "Bash",
                                    "tool_input": {"command": "echo hello world this is english"}}, {}))


class ProcessTest(unittest.TestCase):
    def test_runs_as_hook_and_prints_json(self):
        p = transcript(EN_REPORT)
        try:
            r = subprocess.run([sys.executable, str(HOOK)], capture_output=True, text=True,
                               env={k: v for k, v in os.environ.items() if k != "AGENT_TO_AGENT"},
                               input=json.dumps({"hook_event_name": "Stop", "transcript_path": p}))
        finally:
            os.unlink(p)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["decision"], "block")

    def test_broken_input_is_reported_not_swallowed(self):
        r = subprocess.run([sys.executable, str(HOOK)], capture_output=True, text=True, input="not json")
        self.assertIn("japanese gate hook error", json.loads(r.stdout)["systemMessage"])


if __name__ == "__main__":
    unittest.main()
