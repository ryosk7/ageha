"""Tests for agenttrace.report analyses over Langfuse observation fixtures."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agenttrace import report  # noqa: E402


def gen(trace="t1", inp=0, out=0, cached=0, ttft_ms=0, model="qwen", svc="claude-code", latency=1.0):
    return {"type": "GENERATION", "traceId": trace, "name": "claude_code.llm_request", "model": model,
            "inputUsage": inp, "outputUsage": out, "latency": latency,
            "usageDetails": {"input_cached_tokens": cached},
            "metadata": {"resourceAttributes.service.name": svc, "attributes.ttft_ms": ttft_ms}}


def tool(trace="t1", cmd="ls", name="Bash"):
    return {"type": "TOOL", "traceId": trace, "name": name, "metadata": {"attributes.full_command": cmd}}


class ReportTest(unittest.TestCase):
    def test_usage_by_agent_sorted_by_input(self):
        rows = report.usage_by_agent([gen(inp=100, out=5, model="a"), gen(inp=900, model="b"), gen(inp=50, model="a")])
        self.assertEqual([(r["agent"], r["input"], r["calls"]) for r in rows],
                         [("claude-code [b]", 900, 1), ("claude-code [a]", 150, 2)])

    def test_uncached_prefill_flags_large_uncached_inputs_only(self):
        p = report.uncached_prefill([gen(inp=22000, cached=0, ttft_ms=15000), gen(inp=22000, cached=20000),
                                     gen(inp=3000, cached=0)])
        self.assertEqual(p["requests"], 1)
        self.assertEqual(p["by_agent"]["claude-code [qwen]"]["uncached_tokens"], 22000)
        self.assertAlmostEqual(p["by_agent"]["claude-code [qwen]"]["ttft_s"], 15.0)

    def test_repeated_tool_calls_per_trace(self):
        obs = [tool(cmd="make verify")] * 3 + [tool(cmd="ls")] * 2 + [tool(trace="t2", cmd="make verify")]
        r = report.repeated_tool_calls(obs)
        self.assertEqual(r, [{"trace": "t1", "call": "Bash: make verify", "times": 3}])

    def test_internal_tool_spans_are_not_counted_as_repeats(self):
        obs = [tool(name="claude_code.tool.execution", cmd="x")] * 5
        self.assertEqual(report.repeated_tool_calls(obs), [])

    def test_failing_tools(self):
        ok = {"name": "claude_code.tool.execution", "metadata": {"attributes.success": True, "attributes.tool_name": "Bash"}}
        bad = {"name": "claude_code.tool.execution",
               "metadata": {"attributes.success": False, "attributes.tool_name": "Edit", "attributes.error_class": "NotFound"}}
        self.assertEqual(report.failing_tools([ok, bad, bad]), [{"tool": "Edit", "error": "NotFound", "count": 2}])

    def test_slow_first_token(self):
        s = report.slow_first_token([gen(inp=1, ttft_ms=12000), gen(inp=1, ttft_ms=2000)])
        self.assertEqual((s["requests"], s["slow"], s["slow_seconds"]), (2, 1, 12.0))

    def test_phase_time(self):
        obs = [{"name": "round 1: implement", "latency": 100}, {"name": "round 2: implement", "latency": 50},
               {"name": "round 1: verify", "latency": 2}, {"name": "contract review", "latency": 30},
               {"name": "claude_code.interaction", "latency": 999}]
        self.assertEqual([(r["phase"], r["count"], r["seconds"]) for r in report.phase_time(obs)],
                         [("implement", 2, 150), ("contract review", 1, 30), ("verify", 1, 2)])

    def test_render_handles_empty(self):
        self.assertIn("0 observations", report.render(report.analyze([])))


if __name__ == "__main__":
    unittest.main()
