"""Tests for agy_adapter.py: agy payloads reach the Claude-format gates and their answers come back in agy form."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ADAPTER = HERE / "agy_adapter.py"


def run(hook: str, payload: dict, env: dict | None = None):
    e = {k: v for k, v in os.environ.items() if k != "AGENT_TO_AGENT"}
    e.update(env or {})
    return subprocess.run([sys.executable, str(ADAPTER), str(HERE / hook)], input=json.dumps(payload),
                          capture_output=True, text=True, env=e)


class AgyAdapterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def transcript(self, text: str) -> str:
        p = self.dir / "t.jsonl"
        p.write_text(json.dumps({"role": "user", "content": "hi"}) + "\n"
                     + json.dumps({"role": "assistant", "content": [{"type": "text", "text": text}]}) + "\n")
        return str(p)

    def stop(self, text: str, **extra):
        return {"conversationId": "c1", "cwd": str(self.dir), "hookEventName": "Stop",
                "transcriptPath": self.transcript(text), "continuationActive": False, **extra}

    def test_english_report_continues_with_reason(self):
        r = run("japanese_gate.py", self.stop("I have finished the implementation and all of the tests pass now."))
        out = json.loads(r.stdout)
        self.assertEqual(out["decision"], "continue")
        self.assertIn("Japanese", out["reason"])

    def test_real_agy_transcript_format(self):
        p = self.dir / "transcript.jsonl"
        rows = [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>x</USER_REQUEST>"},
                {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "読みます。",
                 "tool_calls": "[{'name': 'read_file'}]"},
                {"source": "MODEL", "type": "GENERIC", "content": "1: ---\n2: name: tool output in English"},
                {"source": "MODEL", "type": "PLANNER_RESPONSE",
                 "content": "I am done now and every test passes; here is the final report in English."}]
        p.write_text("".join(json.dumps(r) + "\n" for r in rows))
        r = run("japanese_gate.py", {"conversationId": "c", "cwd": str(self.dir), "hookEventName": "Stop",
                                     "transcriptPath": str(p), "continuationActive": False})
        self.assertEqual(json.loads(r.stdout)["decision"], "continue", r.stderr)

    def test_japanese_report_stops(self):
        r = run("japanese_gate.py", self.stop("実装が終わり、すべてのテストが通りました。変更点は次のとおりです。"))
        self.assertEqual(r.stdout.strip(), "")

    def test_continuation_active_prevents_loop(self):
        r = run("japanese_gate.py", self.stop("This is still English and long enough to be judged.", continuationActive=True))
        self.assertEqual(r.stdout.strip(), "")

    def test_agent_to_agent_exempt(self):
        r = run("japanese_gate.py", self.stop("Agent to agent message in English, long enough."), {"AGENT_TO_AGENT": "1"})
        self.assertEqual(r.stdout.strip(), "")

    def test_unreadable_transcript_fails_open_with_notice(self):
        p = self.stop("x")
        p["transcriptPath"] = str(self.dir / "missing.jsonl")
        r = run("japanese_gate.py", p)
        self.assertEqual(r.stdout.strip(), "")
        self.assertIn("could not read", r.stderr)

    def test_verify_gate_failure_continues(self):
        repo = self.dir / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / "Makefile").write_text("verify:\n\t@echo boom; exit 1\n")
        state = self.dir / "state"
        env = {"AGENT_VERIFY_STATE_DIR": str(state), "XDG_STATE_HOME": str(state)}
        start = {"conversationId": "c2", "cwd": str(repo), "hookEventName": "SessionStart"}
        self.assertEqual(run("verify_gate.py", start, env).stdout.strip(), "")
        (repo / "new.txt").write_text("change\n")
        r = run("verify_gate.py", {**start, "hookEventName": "Stop", "continuationActive": False}, env)
        out = json.loads(r.stdout)
        self.assertEqual(out["decision"], "continue")
        self.assertIn("boom", out["reason"])


if __name__ == "__main__":
    unittest.main()
