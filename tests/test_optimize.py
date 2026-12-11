"""agent-optimize: metrics, deltas, report, history, pending/ack, lock, session-start notice. No network."""

import fcntl
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
from agentoptimize import core, metrics as M  # noqa: E402


def analysis(n=6, calls=10):
    return {"usage_by_agent": [{"agent": "claude", "calls": calls, "input": 1000, "cached": 800},
                               {"agent": "implement", "calls": 5, "input": 500, "cached": 0}],
            "uncached_prefill": {"requests": 3, "by_agent": {f"agent{i}": {"requests": 1, "uncached_tokens": 100 * i}
                                                             for i in range(n)}},
            "slow_first_token": {"requests": 20, "slow": 4, "slow_seconds": 61.5},
            "repeated_tool_calls": [{"trace": "t", "call": f"Read: f{i}|x", "times": 3} for i in range(n)],
            "failing_tools": [{"tool": f"tool{i}", "error": "E", "count": 2} for i in range(n)],
            "agent_tasks": []}


class MetricsTest(unittest.TestCase):
    def test_trace_metrics(self):
        m = M.trace_metrics(analysis())
        self.assertEqual(m, {"llm_calls": 15, "input_tokens": 1500, "cached_tokens": 800,
                             "uncached_prefill_requests": 3, "slow_first_token_requests": 4,
                             "failing_tool_calls": 12, "repeated_tool_calls": 6})

    def test_uncapped_repeated_calls_count(self):
        self.assertEqual(M.trace_metrics(analysis(n=25))["repeated_tool_calls"], 25)

    def test_bad_input_raises_value_error(self):
        for bad in ([], {}, {**analysis(), "usage_by_agent": {}},
                    {**analysis(), "usage_by_agent": [{"calls": True, "input": 1, "cached": 1}]},
                    {**analysis(), "failing_tools": [{"tool": "x"}]},
                    {**analysis(), "slow_first_token": None}):
            with self.assertRaises(ValueError, msg=str(bad)[:80]):
                M.trace_metrics(bad)

    def test_task_metrics(self):
        m = M.task_metrics([{"status": "merged", "rounds": 1, "pinned": True},
                            {"status": "escalated", "rounds": 2}, {"status": "contract_rejected", "rounds": 0}])
        self.assertEqual((m["tasks"], m["merged"], m["escalated"], m["contract_rejected"], m["contract_pinned"],
                          m["mean_rounds"]), (3, 1, 1, 1, 1, 1.5))
        self.assertIsNone(M.task_metrics([])["mean_rounds"])

    def test_delta(self):
        d = M.delta({"llm_calls": 80, "merged": 5, "mean_rounds": 1.5}, {"llm_calls": 100, "merged": 0, "mean_rounds": 2.0})
        self.assertEqual(d["llm_calls"], {"abs": -20, "pct": -20.0})
        self.assertEqual(d["merged"], {"abs": 5, "pct": None})
        self.assertEqual(d["mean_rounds"], {"abs": -0.5, "pct": -25.0})
        self.assertEqual(d["tasks"], {"abs": None, "pct": None})
        self.assertTrue(all(v == {"abs": None, "pct": None} for v in M.delta({"llm_calls": 1}, None).values()))


class RunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.state = base / "optimize"
        self.trace = base / "trace.json"
        self.trace.write_text(json.dumps(analysis()))
        self.env = mock.patch.dict(os.environ, {"AGENT_OPTIMIZE_STATE_DIR": str(self.state),
                                                "AGENT_OPTIMIZE_TRACE_JSON": str(self.trace),
                                                "AGENTKIT_STATE_DIR": str(base / "agentkit")})
        self.env.start()
        from agentkit import store
        self.store, self._root = store, store.ROOT
        store.ROOT = base / "agentkit"

    def tearDown(self):
        self.env.stop()
        self.store.ROOT = self._root
        self.tmp.cleanup()

    def history(self):
        f = self.state / "metrics.jsonl"
        return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []

    def test_run_writes_history_report_and_pending(self):
        r = core.run()
        self.assertEqual(r.outcome, "ok")
        text = r.report.read_text()
        self.assertIn("| Metric | Previous | Current | Change | Change (%) |", text)
        self.assertIn("f4\\|x", text)  # 5th row shown, pipe escaped
        self.assertNotIn("f5", text)  # 6th row not shown
        self.assertIn("Requests with a slow first token: 4 / 20", text)
        self.assertEqual(len(self.history()), 1)
        self.assertEqual(core.pending(), r.report)

    def test_second_run_has_deltas_and_a_new_report(self):
        first = core.run()
        self.trace.write_text(json.dumps(analysis(calls=5)))
        second = core.run()
        self.assertNotEqual(first.report, second.report)
        self.assertEqual(self.history()[-1]["delta"]["llm_calls"], {"abs": -5, "pct": -33.3})

    def test_bad_trace_input_is_an_error_report_with_pending(self):
        self.trace.write_text("{}")
        r = core.run()
        self.assertEqual(r.outcome, "error")
        self.assertIn("Error", r.report.read_text())
        self.assertEqual(self.history(), [])
        self.assertEqual(core.pending(), r.report)

    def test_dry_run_changes_no_history_or_pending(self):
        core.run()
        before = (self.state / "pending").read_text()
        r = core.run(dry_run=True)
        self.assertTrue(r.report.is_file())
        self.assertEqual(len(self.history()), 1)
        self.assertEqual((self.state / "pending").read_text(), before)

    def test_no_langfuse_config_still_counts_tasks(self):
        del os.environ["AGENT_OPTIMIZE_TRACE_JSON"]
        with mock.patch("agenttrace.otlp.load_config", return_value=None):
            r = core.run()
        self.assertEqual(r.outcome, "no_data")
        self.assertIn("Langfuse is not configured", r.report.read_text())
        self.assertIn("tasks", self.history()[-1]["metrics"])

    def test_fetch_failure_is_reported_not_hidden(self):
        del os.environ["AGENT_OPTIMIZE_TRACE_JSON"]
        with mock.patch("agenttrace.otlp.load_config", return_value=object()), \
                mock.patch("agenttrace.report.fetch", side_effect=OSError("connection refused")):
            r = core.run()
        self.assertIn("connection refused", r.report.read_text())

    def test_truncation_note(self):
        del os.environ["AGENT_OPTIMIZE_TRACE_JSON"]
        obs = [{"traceId": "t", "name": "x"}] * core.tunables.value("optimizer_fetch_limit")
        with mock.patch("agenttrace.otlp.load_config", return_value=object()), \
                mock.patch("agenttrace.report.fetch", return_value=obs):
            r = core.run()
        self.assertIn("Caution: the fetch hit its limit", r.report.read_text())

    def test_corrupt_history_line_means_no_delta(self):
        self.state.mkdir(parents=True)
        (self.state / "metrics.jsonl").write_text("{not json\n")
        r = core.run()
        self.assertEqual(r.outcome, "ok")
        lines = (self.state / "metrics.jsonl").read_text().splitlines()
        self.assertEqual(json.loads(lines[-1])["delta"]["llm_calls"], {"abs": None, "pct": None})

    def test_lock_held_writes_nothing(self):
        self.state.mkdir(parents=True)
        with open(self.state / "lock", "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            r = core.run()
        self.assertEqual(r.outcome, "locked")
        self.assertEqual(list(self.state.glob("report-*")), [])

    def test_ack(self):
        core.run()
        self.assertTrue(core.ack())
        self.assertIsNone(core.pending())
        self.assertFalse(core.ack())


class CliAndNoticeTest(unittest.TestCase):
    def test_cli_run_and_notice(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "trace.json").write_text(json.dumps(analysis()))
            env = {**os.environ, "AGENT_OPTIMIZE_STATE_DIR": str(base / "opt"),
                   "AGENT_OPTIMIZE_TRACE_JSON": str(base / "trace.json"), "AGENTKIT_STATE_DIR": str(base / "ak"),
                   "HOME": str(base), "AGENT_HYGIENE_CONFIG": str(base / "none.json"),
                   "AGENT_HYGIENE_STATE_DIR": str(base / "hy")}
            env.pop("AGENT_TO_AGENT", None)
            (base / "none.json").write_text(json.dumps({  # an empty hygiene config: only the optimizer can speak
                "entrypoints": {}, "memory_globs": [], "memory_index_budget": 200, "memory_max_age_days": 30,
                "commands": [], "subcommands": {}, "retired": {}, "runtime_prefixes": []}))
            p = subprocess.run([str(ROOT / "bin" / "ageha"), "optimize", "run"], capture_output=True, text=True, env=env)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("Report:", p.stdout)
            hook = subprocess.run([sys.executable, str(ROOT / "hooks" / "hygiene_notice.py")], capture_output=True,
                                  text=True, env=env, input="{}")
            self.assertIn("There is an unread harness optimization report", hook.stdout)
            subprocess.run([str(ROOT / "bin" / "ageha"), "optimize", "ack"], check=True, capture_output=True, env=env)
            hook = subprocess.run([sys.executable, str(ROOT / "hooks" / "hygiene_notice.py")], capture_output=True,
                                  text=True, env=env, input="{}")
            self.assertNotIn("optimization report", hook.stdout)


if __name__ == "__main__":
    unittest.main()


class ProposeTest(unittest.TestCase):
    """Proposals become specs only; judge paths, tests and broad globs are rejected."""

    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.fake = base / "fake"
        self.fake.mkdir()
        wrapper = base / "claude"
        wrapper.write_text(f"#!/bin/sh\nFAKE_ROLE=claude exec {sys.executable} {HERE / 'fake_agent.py'} \"$@\"\n")
        wrapper.chmod(0o755)
        self.report = base / "report.md"
        self.report.write_text("# report\nretry rate 40% (+20)\n")
        self.env = mock.patch.dict(os.environ, {"FAKE_DIR": str(self.fake), "AGENT_OPTIMIZE_STATE_DIR": str(base / "st"),
                                                "AGEHA_REGISTRY": str(HERE / "models.test.json"),
                                                "AGEHA_MODELS_OVERLAY": str(base / "none.json"),
                                                "AGENTKIT_CLAUDE": str(wrapper)})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_admissible_proposals_become_specs_and_judge_paths_are_rejected(self):
        from agentoptimize import propose
        good = {"title": "proxy: shorter follow-up prompt # v2", "problem": "p", "evidence": "retry rate 40%",
                "change": "trim FOLLOW_UP", "allowed_paths": ["agentkit/agents.py"], "expected_effect": "retry down"}
        bad = [{**good, "title": "Relax evals", "allowed_paths": ["evals/cases/x.json"]},
               {**good, "title": "Edit tests", "allowed_paths": ["tests/test_task.py"]},
               {**good, "title": "Everything", "allowed_paths": ["agentkit/*"]}]
        (self.fake / "propose-1.json").write_text(json.dumps({"proposals": [good, *bad]}))
        written, rejected = propose.propose(self.report)
        self.assertEqual(len(written), 1)
        self.assertEqual(len(rejected), 2)  # at most optimizer_max_proposals are considered: the 4th is never read
        from agentkit.spec import parse
        spec = parse(written[0].read_text())
        self.assertEqual(list(spec.allowed_paths), ["agentkit/agents.py"])
        self.assertEqual(spec.title, "proxy: shorter follow-up prompt # v2")  # a ':' in the title stays valid YAML
        self.assertIn("retry rate 40%", written[0].read_text())
        prompt = (self.fake / "prompt-propose-1.txt").read_text()
        self.assertIn("retry rate 40% (+20)", prompt)
        argv = json.loads((self.fake / "argv-propose-1.json").read_text())
        self.assertEqual(argv[argv.index("--tools") + 1], "Read,Grep,Glob")  # read-only
