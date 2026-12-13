"""A claude-code run that finished with its structured answer is not an error because auto mode could not check
some tool calls; every other `is_error` result is still raised and classified."""

import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

from agentkit import runtimes  # noqa: E402
from test_stream import StreamTestBase  # noqa: E402

UNCHECKED = ("Auto mode could not check some actions Claude tried, so they did not run: Bash (2 calls). To run them, "
             "try again or use another permission mode. [auto_mode_unchecked]")
LIMIT = "You've hit your usage limit. Try again at 2:12 PM."
VERDICT = {"verdict": "approve", "findings": []}
RECORD = {"type": "result", "subtype": "success", "terminal_reason": "completed", "is_error": True,
          "session_id": "s1", "structured_output": VERDICT, "errors": [UNCHECKED]}


class AutoModeUncheckedTest(StreamTestBase):
    def _call(self, record: dict) -> runtimes.Reply:
        return runtimes.call(self.claude("model-c", [{"type": "system"}, record]), self.req())

    def _kind(self, record: dict) -> str:
        with self.assertRaises(runtimes.AgentError) as ctx:
            self._call(record)
        return ctx.exception.kind

    def test_finished_with_structured_answer_is_a_reply(self):  # G1
        reply = self._call(RECORD)
        self.assertEqual(reply.structured, VERDICT)
        self.assertEqual(reply.session_id, "s1")

    def test_other_results_are_raised_as_today(self):  # G2
        without = {k: v for k, v in RECORD.items() if k != "structured_output"}
        cases = [
            (without, "agent_error"),
            ({**RECORD, "structured_output": None}, "agent_error"),
            ({**RECORD, "subtype": "error_during_execution"}, "agent_error"),
            ({**RECORD, "subtype": None}, "agent_error"),
            ({**RECORD, "errors": [UNCHECKED, LIMIT]}, "rate_limited"),
            ({**RECORD, "errors": [UNCHECKED, "boom"]}, "agent_error"),
            ({**RECORD, "errors": [UNCHECKED, 3]}, "agent_error"),
            ({**RECORD, "errors": []}, "agent_error"),
            ({**RECORD, "errors": UNCHECKED}, "agent_error"),
            ({**RECORD, "result": "exceeded the 16384 output token maximum.", "errors": [LIMIT]}, "output_cap"),
        ]
        for record, kind in cases:
            with self.subTest(record=record):
                self.assertEqual(self._kind(record), kind)


if __name__ == "__main__":
    unittest.main()
