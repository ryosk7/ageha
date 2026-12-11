"""LangGraph task pipeline tests: checkpoints, node sequence, event parity, tracing guard, fault tolerance."""

import io
import json
import os
import sqlite3
import subprocess
import sys
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

from agentkit import evals, graph, spec as specmod, store, task as taskmod  # noqa: E402
from langgraph.checkpoint.sqlite import SqliteSaver  # noqa: E402
from test_task import AGENT_TASK, FAIL_REVIEW, RepoFixture, fail_review  # noqa: E402

# Baseline event-type sequences recorded from the pre-LangGraph pipeline (before changing agentkit/task.py).
# Each entry maps a case/scenario to one event-type list per task created, in creation order.
_PREP = ["task_started", "context_loaded", "step", "contract_reviewed"]
_ROUND1 = ["step", "implemented", "step", "verified", "step", "intent_reviewed", "step", "reviewed", "decided"]
_ROUNDN = ["step", "implemented", "step", "verified", "step", "reviewed", "decided"]
_MERGE1 = [*_PREP, *_ROUND1, "step", "merged"]

BASELINE_EVAL_EVENTS: dict[str, list[list[str]]] = {
    "agent-timeout-keeps-the-work": [[*_PREP, "step", "stopped"]],
    "contract-accepted-spec-is-pinned": [
        _MERGE1,
        ["task_started", "context_loaded", "contract_pinned", *_ROUND1, "step", "merged"],
    ],
    "contract-advice-does-not-block": [_MERGE1],
    "fix-that-surfaces-a-new-finding-keeps-going": [[*_PREP, *_ROUND1, *_ROUNDN, *_ROUNDN, "step", "merged"]],
    "hidden-acceptance-check-gates": [[
        *_PREP, "step", "implemented", "step", "verified", "verified", "decided",
        "step", "implemented", "step", "verified", "verified",
        "step", "intent_reviewed", "step", "reviewed", "decided", "step", "merged",
    ]],
    "nothing-fixed-stops-early": [[*_PREP, *_ROUND1, *_ROUNDN, "stopped"]],
    "output-cap-is-a-typed-stop": [[*_PREP, "step", "stopped"]],
    "pathological-finding-without-reproduction-is-minor": [_MERGE1],
    "spec-conflict-stops-for-redesign": [[*_PREP, *_ROUND1, "redesign", "step", "spec_amendment_refused", "stopped"]],
    "weakened-test-needs-a-human": [[
        *_PREP, "step", "implemented", "step", "verified", "verified",
        "step", "intent_reviewed", "step", "reviewed", "decided", "step", "needs_human",
    ]],
}

BASELINE_SCENARIO_EVENTS: dict = {
    "merged_one_round": [_MERGE1],
    "merged_after_review_round": [[*_PREP, *_ROUND1, *_ROUNDN, "step", "merged"]],
    "contract_rejected": [[*_PREP, "step", "spec_amendment_refused", "stopped"]],
    "intent_redesign": [[
        *_PREP, "step", "implemented", "step", "verified", "step", "intent_reviewed",
        "redesign", "step", "spec_amended", "step", "contract_reviewed",
        *_ROUND1, "step", "merged",
    ]],
    "consult": [[*_PREP, "step", "implemented", "consulted", "stopped"]],
    # the round rail is a tunable (lifecycle/S4); the test fills in its current value
    "max_rounds": lambda rail: [[*_PREP, *_ROUND1, *(_ROUNDN * (rail - 1)), "stopped"]],
    "resumed_task": [
        [*_PREP, "step", "implemented", "consulted", "stopped", "discarded"],
        ["task_started", "context_loaded", "carried", "contract_pinned", *_ROUND1, "step", "merged"],
    ],
    "rebase_conflict_auto_resume": [
        [*_PREP, *_ROUND1, "step", "stopped", "discarded"],
        ["task_started", "context_loaded", "carried", "contract_pinned", *_ROUNDN, "step", "merged"],
    ],
}


def _assert_plain_json_data(tc: unittest.TestCase, value, path: str = "root") -> None:
    """Assert `value` consists strictly of JSON-serialisable plain Python types (G3)."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return
    if isinstance(value, list):
        for i, item in enumerate(value):
            _assert_plain_json_data(tc, item, f"{path}[{i}]")
        return
    if isinstance(value, dict):
        for k, v in value.items():
            tc.assertIsInstance(k, str, f"non-str key at {path}: {k!r}")
            _assert_plain_json_data(tc, v, f"{path}.{k}")
        return
    tc.fail(f"non-plain-data object at {path}: {type(value).__name__} ({value!r})")


def _read_checkpoints(db_path: Path, thread_id: str) -> list:
    with SqliteSaver.from_conn_string(str(db_path)) as saver:
        return list(reversed(list(saver.list({"configurable": {"thread_id": thread_id}}))))


def _executed_nodes(checkpoints: list) -> list[str]:
    seen: list[str] = []
    for cp in checkpoints:
        for name in cp.checkpoint.get("versions_seen", {}):
            if not name.startswith("__") and name not in seen:
                seen.append(name)
    return seen


class GraphCheckpointTest(RepoFixture):
    def test_merged_task_writes_plain_checkpoints_and_runs_prepare_rounds_finish(self):
        self.script("implement-1.sh", "printf 'def div(a, b):\\n    return a // b\\n' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (0, "merged"), r)
        tid = r["task"]
        db = self.state / "tasks" / tid / "graph.sqlite"
        self.assertTrue(db.is_file(), f"missing {db}")
        checkpoints = _read_checkpoints(db, tid)
        self.assertTrue(checkpoints)
        for cp in checkpoints:
            self.assertEqual(cp.config["configurable"]["thread_id"], tid)
            _assert_plain_json_data(self, cp.checkpoint["channel_values"])
            json.dumps(cp.checkpoint["channel_values"])
        self.assertEqual(_executed_nodes(checkpoints), ["prepare", "rounds", "finish"])

    def test_contract_rejection_ends_after_prepare(self):
        self.script("contract-1.json", json.dumps({"agree": False, "issues": ["no acceptance criteria"]}))
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"], r["stop_reason"]), (4, "escalated", "contract_rejected"), r)
        tid = r["task"]
        db = self.state / "tasks" / tid / "graph.sqlite"
        self.assertTrue(db.is_file(), f"missing {db}")
        checkpoints = _read_checkpoints(db, tid)
        self.assertTrue(checkpoints)
        for cp in checkpoints:
            self.assertEqual(cp.config["configurable"]["thread_id"], tid)
            _assert_plain_json_data(self, cp.checkpoint["channel_values"])
            json.dumps(cp.checkpoint["channel_values"])
        self.assertEqual(_executed_nodes(checkpoints), ["prepare"])


class EventSequenceParityTest(RepoFixture):
    def _events(self) -> list[list[str]]:
        return [types for _, types in evals._observed_events(self.state / "events.db")]

    def test_every_eval_case_matches_recorded_event_sequences(self):
        cases = sorted(evals.CASES.glob("*.json"))
        self.assertEqual({c.stem for c in cases}, set(BASELINE_EVAL_EVENTS))
        for case_file in cases:
            with self.subTest(case=case_file.stem):
                observed: list[tuple[str, list[str]]] = []
                outcome = evals.replay(case_file, on_tasks=observed.extend)
                self.assertTrue(outcome.ok, outcome.detail)
                self.assertEqual([types for _, types in observed], BASELINE_EVAL_EVENTS[case_file.stem])

    def test_merged_one_round_event_sequence(self):
        self.script("implement-1.sh", "printf 'def div(a, b):\\n    return a // b\\n' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (0, "merged"), r)
        self.assertEqual(self._events(), BASELINE_SCENARIO_EVENTS["merged_one_round"])

    def test_merged_after_review_round_event_sequence(self):
        self.script("implement-1.sh", "echo 'def div(a, b): return a // b' >> calc.py\n")
        self.script("review-1.json", json.dumps(FAIL_REVIEW))
        self.script("implement-2.sh", "echo '# handles zero' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"], r["rounds"]), (0, "merged", 2), r)
        self.assertEqual(self._events(), BASELINE_SCENARIO_EVENTS["merged_after_review_round"])

    def test_contract_rejected_event_sequence(self):
        self.script("contract-1.json", json.dumps({"agree": False, "issues": ["no acceptance criteria"]}))
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"], r["stop_reason"]), (4, "escalated", "contract_rejected"), r)
        self.assertEqual(self._events(), BASELINE_SCENARIO_EVENTS["contract_rejected"])

    def test_intent_redesign_event_sequence(self):
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        self.script("intent-1.json", json.dumps({"verdict": "redesign", "reasons": [
            {"kind": "off_purpose", "detail": "handles negative divisors nobody asked for", "evidence": "calc.py:3"}]}))
        self.script("codex-architect-1.json", json.dumps({
            "allowed_paths": ["calc.py", "test_calc.py"],
            "body": "Add div(a, b).\n\n## Out of scope\nNegative divisors.\n",
            "answers": [{"id": "I1", "how": "negative divisors are out of scope"}],
        }))
        self.script("implement-2.sh", "echo 'y = 1' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (0, "merged"), r)
        self.assertEqual(self._events(), BASELINE_SCENARIO_EVENTS["intent_redesign"])

    def test_consult_event_sequence(self):
        self.script("implement-1.result.json", json.dumps({
            "type": "result", "is_error": False, "session_id": "s",
            "result": "CONSULT " + json.dumps({"kind": "too-big", "evidence": "two modules", "proposal": "split"}),
        }))
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"], r["stop_reason"]), (4, "escalated", "consult"), r)
        self.assertEqual(self._events(), BASELINE_SCENARIO_EVENTS["consult"])

    def test_max_rounds_event_sequence(self):
        rail = taskmod.tunables.value("round_rail")
        for n in range(1, rail + 1):
            self.script(f"implement-{n}.sh", f"echo '# try {n}' >> calc.py\n")
            self.script(f"review-{n}.json", json.dumps(fail_review(rail + 1 - n)))
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"], r["stop_reason"]), (4, "escalated", "max_rounds"), r)
        self.assertEqual(self._events(), BASELINE_SCENARIO_EVENTS["max_rounds"](rail))

    def test_resumed_task_event_sequence(self):
        self.script("implement-1.sh", "echo 'KEEP = 1' >> calc.py\n")
        self.script("implement-1.result.json", json.dumps({
            "type": "result", "is_error": False, "session_id": "s",
            "result": "CONSULT " + json.dumps({"kind": "too-big", "evidence": "e", "proposal": "split"}),
        }))
        rc1, first = self.run_task()
        self.assertEqual((rc1, first["stop_reason"]), (4, "consult"), first)
        self.script("implement-2.sh", "echo 'DONE = 1' >> calc.py\n")
        p = subprocess.run([str(AGENT_TASK), "resume", first["task"]], capture_output=True, text=True, env=self.env)
        second = json.loads(p.stdout[p.stdout.index("{\n"):])
        self.assertEqual((p.returncode, second["status"]), (0, "merged"), second)
        self.assertEqual(self._events(), BASELINE_SCENARIO_EVENTS["resumed_task"])

    def test_rebase_conflict_auto_resume_event_sequence(self):
        self.script("implement-1.sh", "printf 'def add(a, b):\\n    return a + b  # mine\\n' > calc.py\n"
                    f"printf 'def add(a, b):\\n    return b + a  # main\\n' > {self.repo}/calc.py\n"
                    f"git -C {self.repo} commit -qam 'main moved'\n")
        self.script("implement-2.sh", "grep -q '<<<<<<<' calc.py && "
                    "printf 'def add(a, b):\\n    return b + a  # main and mine\\n' > calc.py\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (0, "merged"), r)
        self.assertEqual(self._events(), BASELINE_SCENARIO_EVENTS["rebase_conflict_auto_resume"])


class LangSmithTracingGuardTest(unittest.TestCase):
    def _check_disabled_after_import(self, module_name: str) -> None:
        env = {
            **os.environ,
            "LANGSMITH_TRACING": "true",
            "LANGSMITH_TRACING_V2": "true",
            "LANGCHAIN_TRACING_V2": "true",
            "LANGCHAIN_TRACING": "true",
        }
        code = (
            f"import sys; sys.path.insert(0, {str(ROOT)!r}); "
            f"import {module_name}; "
            "import langsmith.utils; "
            "assert langsmith.utils.tracing_is_enabled() is False, langsmith.utils.tracing_is_enabled()"
        )
        p = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_pipeline_import_forces_langsmith_tracing_off(self):
        self._check_disabled_after_import("agentkit.graph")

    def test_council_import_forces_langsmith_tracing_off(self):
        self._check_disabled_after_import("ageha.council")

    def test_importing_task_does_not_import_langgraph(self):
        code = (
            f"import sys; sys.path.insert(0, {str(ROOT)!r}); "
            "import agentkit.task; "
            "assert 'agentkit.graph' not in sys.modules; "
            "assert 'langgraph' not in sys.modules"
        )
        p = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)


class CheckpointFailureTest(RepoFixture):
    @contextmanager
    def _in_process_env(self):
        from agenttrace import otlp
        out, err = io.StringIO(), io.StringIO()
        old_root = store.ROOT
        store.ROOT = self.state
        try:
            with mock.patch.dict(os.environ, self.env, clear=True), \
                    mock.patch.object(otlp, "load_config", return_value=None), \
                    redirect_stdout(out), redirect_stderr(err):
                yield out, err
        finally:
            store.ROOT = old_root

    def _run_in_process(self) -> tuple[int, dict, str]:
        spec = specmod.parse(self.spec.read_text())
        with self._in_process_env() as (out, err):
            rc = taskmod.run(self.repo, spec, "main", "local")
        stdout = out.getvalue()
        report = json.loads(stdout[stdout.index("{\n"):])
        return rc, report, err.getvalue()

    def test_corrupt_checkpoint_db_stops_task_before_first_node(self):
        tid = "20261211-000000-corrupt-db"
        tdir = self.state / "tasks" / tid
        tdir.mkdir(parents=True)
        (tdir / "graph.sqlite").write_bytes(b"not a valid sqlite database" * 20)
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        with mock.patch.object(store, "new_id", return_value=tid):
            rc, report, _ = self._run_in_process()
        self.assertEqual((rc, report["status"], report["stop_reason"]), (1, "error", "error"), report)
        self.assertEqual(self.calls("contract"), 0)
        self.assertEqual(self.calls("implement"), 0)
        self.assertEqual(self.git("branch", "--list", "agent/*"), "")
        self.assertEqual([types for _, types in evals._observed_events(self.state / "events.db")],
                         [["task_started", "stopped"]])

    def _assert_mid_run_write_failure_tolerated(self, fail_step: int, exc: BaseException) -> None:
        self.script("implement-1.sh", "printf 'def div(a, b):\\n    return a // b\\n' >> calc.py\n")
        real_put = SqliteSaver.put
        real_put_writes = SqliteSaver.put_writes
        failed_put = False

        def flaky_put(saver_self, config, checkpoint, metadata, new_versions):
            nonlocal failed_put
            if metadata.get("step") == fail_step:
                failed_put = True
                raise exc
            return real_put(saver_self, config, checkpoint, metadata, new_versions)

        def flaky_put_writes(saver_self, config, writes, task_id, task_path=""):
            if failed_put:
                raise exc
            return real_put_writes(saver_self, config, writes, task_id, task_path)

        with mock.patch.object(SqliteSaver, "put", flaky_put), \
                mock.patch.object(SqliteSaver, "put_writes", flaky_put_writes):
            rc, report, stderr = self._run_in_process()

        self.assertTrue(failed_put, f"expected checkpoint write at step {fail_step} to trigger fault")
        self.assertEqual((rc, report["status"]), (0, "merged"), report)
        self.assertIn("def div", (self.repo / "calc.py").read_text())
        self.assertEqual([types for _, types in evals._observed_events(self.state / "events.db")],
                         BASELINE_SCENARIO_EVENTS["merged_one_round"])
        warn_lines = [ln for ln in stderr.splitlines() if "checkpoint not saved:" in ln]
        self.assertEqual(len(warn_lines), 1, stderr)

    def test_checkpoint_write_failure_after_prepare_still_merges_with_one_stderr_line(self):
        self._assert_mid_run_write_failure_tolerated(1, sqlite3.OperationalError("disk full after prepare"))

    def test_checkpoint_write_failure_after_rounds_still_merges_with_one_stderr_line(self):
        self._assert_mid_run_write_failure_tolerated(2, sqlite3.OperationalError("disk full after rounds"))

    def test_checkpoint_write_failure_after_finish_leaves_merged_outcome_with_one_stderr_line(self):
        self._assert_mid_run_write_failure_tolerated(3, sqlite3.OperationalError("disk full after finish"))

    def test_checkpoint_oserror_after_prepare_is_also_tolerated(self):
        self._assert_mid_run_write_failure_tolerated(1, OSError("read-only filesystem"))


if __name__ == "__main__":
    unittest.main()
