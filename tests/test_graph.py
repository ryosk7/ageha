"""LangGraph task pipeline tests: checkpoints, node sequence, event parity, tracing guard, fault tolerance."""

import copy
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

from agentkit import evals, graph, spec as specmod, store, task as taskmod  # noqa: E402
from langgraph.checkpoint.sqlite import SqliteSaver  # noqa: E402
import parity_trace  # noqa: E402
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
        self.assertEqual(_executed_nodes(checkpoints),
                         ["prepare", "implement", "verify", "intent", "review", "decide", "finish"])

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


class RoundGraphShapeTest(unittest.TestCase):
    """pipeline-graph/S2: the round's parts are nodes; the edges are exactly the results each part can return."""

    def test_compiled_graph_has_exactly_the_round_nodes_and_edges(self):
        g = graph.build(None).get_graph()
        self.assertEqual({n for n in g.nodes if n not in ("__start__", "__end__")},
                         {"prepare", "implement", "verify", "intent", "review", "decide", "finish", "await_human"})
        self.assertEqual({(e.source, e.target) for e in g.edges}, {
            ("__start__", "prepare"), ("prepare", "implement"), ("prepare", "__end__"),
            ("implement", "verify"), ("implement", "implement"), ("implement", "finish"),
            ("verify", "intent"), ("verify", "implement"), ("verify", "finish"),
            ("intent", "review"), ("intent", "implement"), ("intent", "finish"),
            ("review", "decide"),
            ("decide", "implement"), ("decide", "finish"),
            ("finish", "__end__"), ("finish", "await_human"), ("await_human", "__end__"),
        })

    def test_round_routes_reject_a_step_outside_their_row(self):
        outside = {
            "implement": ["bogus"],
            "verify": ["bogus"],
            "intent": ["bogus"],
            "review": ["bogus", "next_round", "end"],
            "decide": ["bogus", "next_part"],
        }
        self.assertEqual(set(graph.ROUND_ROUTES), set(outside))
        for node, steps in outside.items():
            for step in [*steps, None]:
                with self.subTest(node=node, step=step), self.assertRaises(ValueError):
                    graph.ROUND_ROUTES[node]({"step": step} if step is not None else {})

    def test_round_routes_pass_the_steps_of_their_row(self):
        rows = {
            "implement": {"next_part", "next_round", "end"},
            "verify": {"next_part", "next_round", "end"},
            "intent": {"next_part", "next_round", "end"},
            "review": {"next_part"},
            "decide": {"next_round", "end"},
        }
        for node, steps in rows.items():
            for step in steps:
                with self.subTest(node=node, step=step):
                    self.assertEqual(graph.ROUND_ROUTES[node]({"step": step}), step)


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

    # checkpoint steps of a one-round merge: 1 prepare, 2 implement, 3 verify, 4 intent, 5 review, 6 decide,
    # 7 finish; "after rounds" is after the round's last node
    def test_checkpoint_write_failure_after_rounds_still_merges_with_one_stderr_line(self):
        self._assert_mid_run_write_failure_tolerated(6, sqlite3.OperationalError("disk full after rounds"))

    def test_checkpoint_write_failure_after_finish_leaves_merged_outcome_with_one_stderr_line(self):
        self._assert_mid_run_write_failure_tolerated(7, sqlite3.OperationalError("disk full after finish"))

    def test_checkpoint_oserror_after_prepare_is_also_tolerated(self):
        self._assert_mid_run_write_failure_tolerated(1, OSError("read-only filesystem"))


def _flip(s: str) -> str:
    """The same text with one character changed (or one added to an empty text)."""
    return ("Y" if s[:1] == "X" else "X") + s[1:] if s else "X"


class ParityTraceTest(unittest.TestCase):
    """Tree-independent invariants of the parity trace harness (tests/parity_trace.py)."""

    def _assert_calls_match_records(self, label: str, trace: dict) -> None:
        # (d) codex (prompt on stdin)
        codex_calls = [c for c in trace["calls"] if c["name"] == "codex"]
        codex_argv = [k for k in trace["records"] if re.fullmatch(r"codex-argv-\d+\.json", k)]
        codex_prompts = [trace["records"][k] for k in trace["records"] if re.fullmatch(r"codex-prompt-\d+\.txt", k)]
        self.assertEqual(len(codex_calls), len(codex_argv), f"{label}: codex calls vs records")
        self.assertEqual(sorted(c["stdin"] for c in codex_calls), sorted(codex_prompts), f"{label}: codex prompts")

        # (d) agy (prompt in argv as -p=<prompt>, stdin not read)
        agy_calls = [c for c in trace["calls"] if c["name"] == "agy"]
        agy_argv = [k for k in trace["records"] if re.fullmatch(r"agy-argv-\d+\.json", k)]
        agy_prompts = [trace["records"][k] for k in trace["records"] if re.fullmatch(r"agy-prompt-\d+\.txt", k)]
        self.assertEqual(len(agy_calls), len(agy_argv), f"{label}: agy calls vs records")
        agy_call_prompts = []
        for c in agy_calls:
            attached = [a for a in c["argv"] if a.startswith("-p=")]
            self.assertEqual(len(attached), 1, f"{label}: agy call must pass prompt as one -p= argv element")
            agy_call_prompts.append(attached[0][3:])
        self.assertEqual(sorted(agy_call_prompts), sorted(agy_prompts), f"{label}: agy prompts")

        # (d) implement and claude (prompt on stdin)
        agent_calls = [c for c in trace["calls"] if c["name"] in ("implement", "claude")]
        agent_argv = [k for k in trace["records"] if re.fullmatch(r"argv-[a-z]+-\d+\.json", k)]
        agent_prompts = [trace["records"][k] for k in trace["records"] if re.fullmatch(r"prompt-[a-z]+-\d+\.txt", k)]
        self.assertEqual(len(agent_calls), len(agent_argv), f"{label}: agent calls vs records")
        self.assertEqual(sorted(c["stdin"] for c in agent_calls), sorted(agent_prompts), f"{label}: agent prompts")

    def _assert_abbreviation_length(self, merged_run: dict) -> None:
        merged = merged_run["trace"]
        raw_stdout = merged_run["raw"]["outputs"][0]["stdout"]
        m = re.search(r"main@([0-9a-f]+)", raw_stdout)
        self.assertIsNotNone(m, raw_stdout)
        raw_abbrev = m.group(1)
        self.assertGreater(len(raw_abbrev), 7, raw_abbrev)
        short_abbrev = raw_abbrev[:7]

        norm_stdout = merged["outputs"][0]["stdout"]
        self.assertIn(f"main@<SHA1:{len(raw_abbrev)}>", norm_stdout)
        self.assertNotIn(f"main@{raw_abbrev}", norm_stdout)
        self.assertNotIn(f"main@{short_abbrev}", norm_stdout)
        self.assertIsNone(re.search(r"main@[0-9a-f]", norm_stdout), norm_stdout)

        mod_raw = copy.deepcopy(merged_run["raw"])
        mod_raw["outputs"][0]["stdout"] = raw_stdout.replace(f"main@{raw_abbrev}", f"main@{short_abbrev}", 1)
        mod_norm = parity_trace.normalise(mod_raw, merged_run["base"], merged_run["facts"], merged_run["task_ids"],
                                          merged_run["commits"])
        mod_stdout = mod_norm["outputs"][0]["stdout"]
        self.assertIn("main@<SHA1:7>", mod_stdout)
        self.assertNotIn(f"main@{short_abbrev}", mod_stdout)
        self.assertNotIn(f"main@{raw_abbrev}", mod_stdout)
        self.assertIsNone(re.search(r"main@[0-9a-f]", mod_stdout), mod_stdout)
        self.assertNotEqual(
            parity_trace.section_digests(mod_norm)["outputs"],
            parity_trace.section_digests(merged)["outputs"],
        )
        self.assertNotEqual(parity_trace.digest(mod_norm), parity_trace.digest(merged))

    def test_every_covered_run_trace_invariants(self):
        suite_facts = os.environ.get("AGEHA_FACTS_DIR")
        with tempfile.TemporaryDirectory() as caller:
            report = Path(caller) / "report.json"
            caller_env = {"AGEHA_REPORT": str(report), "AGEHA_IN_TAB": "1", "AGEHA_CALLER_PID": "1"}
            with mock.patch.dict(os.environ, caller_env):
                runs, twins = parity_trace.trace_all()
                self.assertEqual({k: os.environ.get(k) for k in caller_env}, caller_env)
            # the caller's report and tab never reach a traced run, and its report is not written
            self.assertFalse(report.exists(), "a traced run wrote the caller's AGEHA_REPORT")
        for label, r in [*runs.items(), *((f"{k} (second trace)", v) for k, v in twins.items())]:
            for key in caller_env:
                self.assertNotIn(key, r["env"], f"{label}: the caller's {key} reached the run")

        # (i) run names equal BASELINE_SCENARIO_EVENTS plus checked-in evals/cases/*.json stems,
        # computed directly from the checkout path, and covered_cases() ignores AGEHA_EVALS_DIR
        expected_cases = sorted((ROOT / "evals" / "cases").glob("*.json"))
        expected_names = set(BASELINE_SCENARIO_EVENTS) | {c.stem for c in expected_cases}
        self.assertEqual(set(runs), expected_names)
        self.assertEqual(set(twins), expected_names)
        with tempfile.TemporaryDirectory() as empty_dir, \
                mock.patch.dict(os.environ, {"AGEHA_EVALS_DIR": empty_dir}):
            self.assertEqual(parity_trace.covered_cases(), expected_cases)

        # (a)-(d) hold for both traces of every covered run
        all_facts = [r["facts"] for r in [*runs.values(), *twins.values()]]
        self.assertEqual(len(set(all_facts)), len(all_facts), "every covered run has its own facts dir")
        for label, r in [*runs.items(), *((f"{k} (second trace)", v) for k, v in twins.items())]:
            t, raw = r["trace"], r["raw"]
            # (a) fresh empty facts dir per trace, reaching every agent-task process unchanged
            self.assertEqual(r["env"].get("AGEHA_FACTS_DIR"), r["facts"], label)
            self.assertTrue(r["facts_was_empty"], label)
            self.assertNotEqual(r["facts"], suite_facts, label)
            self.assertTrue(r["cli_envs"], f"{label}: no agent-task process was recorded")
            for env in r["cli_envs"]:
                self.assertIs(env, r["env"], f"{label}: an agent-task process got another environment")
            # (b) one output per exit code; eval cases record as many exit codes as their `runs`
            self.assertEqual(len(t["outputs"]), len(t["exit_codes"]), label)
            if r["runs"] is not None:
                self.assertEqual(len(t["exit_codes"]), r["runs"], label)
            # (c) moved originals (`orig-bin`) never appear in raw records, events, tasks or outputs
            for key in ("records", "events", "tasks", "outputs"):
                self.assertNotIn("orig-bin", json.dumps(raw[key], ensure_ascii=False), f"{label}: {key}")
            # (d) calls and fakes' records agree per transport
            self._assert_calls_match_records(label, t)

        # two traces of every covered run are equal after normalisation
        for name, second in twins.items():
            diff = parity_trace.first_difference(runs[name]["trace"], second["trace"])
            if diff:
                self.fail(parity_trace.difference_message(name, diff))

        # (e) intent_redesign architect call through codex is in calls and records (both traces)
        for redesign_run in (runs["intent_redesign"], twins["intent_redesign"]):
            redesign = redesign_run["trace"]
            self.assertTrue(any(c["name"] == "codex" and c["model"] == "codex"
                                and "you are the ARCHITECT in agent-task" in c["stdin"]
                                for c in redesign["calls"]))
            self.assertIn("codex-prompt-1.txt", redesign["records"])
            self.assertIn("codex-argv-1.json", redesign["records"])

        # (f) digest sensitivity on copies of normalised traces (both traces)
        for redesign_run, merged_run in ((runs["intent_redesign"], runs["merged_one_round"]),
                                         (twins["intent_redesign"], twins["merged_one_round"])):
            redesign = redesign_run["trace"]
            changed = copy.deepcopy(redesign)
            idx = next(i for i, c in enumerate(changed["calls"]) if "you are the ARCHITECT in agent-task" in c["stdin"])
            changed["calls"][idx]["stdin"] = _flip(changed["calls"][idx]["stdin"])
            self.assertNotEqual(parity_trace.digest(changed), parity_trace.digest(redesign))

            merged = merged_run["trace"]
            changed = copy.deepcopy(merged)
            changed["calls"][0]["model"] = _flip(changed["calls"][0]["model"])
            self.assertNotEqual(parity_trace.digest(changed), parity_trace.digest(merged))

            stdout = merged["outputs"][0]["stdout"]
            self.assertIn("[agent-task] round 1: implementing (", stdout)
            self.assertIn('"status"', stdout)
            changed = copy.deepcopy(merged)
            changed["outputs"][0]["stdout"] = stdout.replace("round 1: implementing (", "round 1: implementinG (", 1)
            self.assertNotEqual(parity_trace.digest(changed), parity_trace.digest(merged))

            changed = copy.deepcopy(merged)
            changed["outputs"][0]["stderr"] = _flip(changed["outputs"][0]["stderr"])
            self.assertNotEqual(parity_trace.digest(changed), parity_trace.digest(merged))

        # (g) timeout message names the fixture's own wrapper path (both traces)
        for timeout_run in (runs["agent-timeout-keeps-the-work"], twins["agent-timeout-keeps-the-work"]):
            timeout = timeout_run["trace"]
            stopped = [e for e in timeout["events"] if e[2] == "stopped"]
            haystack = json.dumps([timeout["tasks"], stopped], ensure_ascii=False)
            self.assertRegex(haystack, r"<BASE>/bin/(implement|claude|codex|agy) timed out")

        # (h) abbreviated SHA keeps its displayed length in normalised trace and affects outputs + whole digest
        for merged_run in (runs["merged_one_round"], twins["merged_one_round"]):
            self._assert_abbreviation_length(merged_run)

        # (j) a round's tree SHA is stable: the normalised trace keeps it exactly as in the raw trace
        for merged_run in (runs["merged_one_round"], twins["merged_one_round"]):
            raw_tree = merged_run["raw"]["tasks"][0]["rounds"][0]["tree"]
            self.assertRegex(raw_tree, r"^[0-9a-f]{40}$")
            self.assertNotIn(raw_tree, merged_run["commits"])
            self.assertEqual(merged_run["trace"]["tasks"][0]["rounds"][0]["tree"], raw_tree)

    @staticmethod
    def _synthetic(tree: str, commit: str) -> dict:
        return {
            "calls": [],
            "records": {},
            "events": [["T1", 1, "task_started", {"base_sha": commit}]],
            "tasks": [{"rounds": [{"n": 1, "tree": tree, "head": commit}]}],
            "exit_codes": [0],
            "outputs": [{"stdout": f"main@{commit[:8]} tree {tree}", "stderr": ""}],
        }

    def _digest(self, trace: dict, commits: set[str]) -> str:
        return parity_trace.digest(parity_trace.normalise(trace, Path("/tmp/b"), "/tmp/f", ["T1"], commits))

    def test_a_changed_tree_sha_changes_the_digest(self):
        commit = "c" * 40
        a, b = self._synthetic("a" * 40, commit), self._synthetic("b" * 40, commit)
        self.assertEqual(a["tasks"][0]["rounds"][0]["tree"], "a" * 40)
        self.assertNotEqual(self._digest(a, {commit}), self._digest(b, {commit}))
        norm = parity_trace.normalise(a, Path("/tmp/b"), "/tmp/f", ["T1"], {commit})
        self.assertEqual(norm["tasks"][0]["rounds"][0]["tree"], "a" * 40)
        self.assertEqual(norm["tasks"][0]["rounds"][0]["head"], "<SHA1>")

    def test_a_changed_commit_sha_keeps_the_digest(self):
        tree = "a" * 40
        c, d = "c" * 40, "d" * 40
        self.assertEqual(self._digest(self._synthetic(tree, c), {c}), self._digest(self._synthetic(tree, d), {d}))

    def test_only_unique_abbreviations_of_commits_are_replaced(self):
        commit, tree = "1234567" + "a" * 33, "1234567" + "b" * 33
        trace = self._synthetic(tree, commit)
        trace["outputs"][0]["stdout"] = "c 1234567a t 1234567b both 1234567"
        norm = parity_trace.normalise(trace, Path("/tmp/b"), "/tmp/f", ["T1"], {commit})
        self.assertEqual(norm["outputs"][0]["stdout"], "c <SHA1:8> t 1234567b both <SHA1:7>")
        # with the tree's SHA in the set too, the 7-digit prefix is no longer unique and stays verbatim
        norm = parity_trace.normalise(trace, Path("/tmp/b"), "/tmp/f", ["T1"], {commit, tree})
        self.assertTrue(norm["outputs"][0]["stdout"].endswith("both 1234567"))

    def test_agy_transport_record_matching_uses_attached_p_flag_not_stdin(self):
        trace = {
            "calls": [{"name": "agy", "model": "agy", "argv": ["-p=review prompt body", "--json"], "stdin": "ignored"}],
            "records": {"agy-argv-1.json": '["-p=review prompt body", "--json"]',
                        "agy-prompt-1.txt": "review prompt body"},
        }
        self._assert_calls_match_records("agy-synthetic", trace)

    def test_cli_prints_only_hex_digests_on_success_and_stderr_on_mismatch(self):
        sha = "a" * 40
        sample = {
            "calls": [],
            "records": {},
            "events": [["T1", 1, "task_started", {"base_sha": sha}]],
            "tasks": [],
            "exit_codes": [0],
            "outputs": [{"stdout": f"main@{sha[:8]}", "stderr": ""}],
        }
        norm = parity_trace.normalise(sample, Path("/tmp/b"), "/tmp/f", ["T1"], {sha})
        self.assertIn("main@<SHA1:8>", norm["outputs"][0]["stdout"])

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(parity_trace, "trace_all",
                               return_value=({"demo": {"trace": norm}}, {"demo": {"trace": copy.deepcopy(norm)}})), \
                redirect_stdout(out), redirect_stderr(err):
            rc = parity_trace.main()
        self.assertEqual((rc, err.getvalue()), (0, ""))
        self.assertNotIn("<SHA", out.getvalue())
        parsed = json.loads(out.getvalue())
        self.assertEqual(set(parsed), {"demo"})
        self.assertRegex(parsed["demo"]["digest"], r"^[0-9a-f]{64}$")
        self.assertEqual(set(parsed["demo"]["sections"]), set(parity_trace.SECTIONS))
        for hex_digest in parsed["demo"]["sections"].values():
            self.assertRegex(hex_digest, r"^[0-9a-f]{64}$")

        changed = copy.deepcopy(norm)
        changed["outputs"][0]["stdout"] = "main@<SHA1:7>"
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(parity_trace, "trace_all",
                               return_value=({"demo": {"trace": norm}}, {"demo": {"trace": changed}})), \
                redirect_stdout(out), redirect_stderr(err):
            rc = parity_trace.main()
        self.assertEqual((rc, out.getvalue()), (1, ""))
        self.assertIn("demo traced twice differs", err.getvalue())


if __name__ == "__main__":
    unittest.main()
