"""Roadmap lifecycle/S4: every runtime-shaping number is a registered tunable (D-0044)."""

import ast
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))  # on its own, not only after another module put it there (tools/ptest.py)

from agentkit import tunables  # noqa: E402

PACKAGES = ("agentkit", "ageha", "agentoptimize", "agenthygiene", "agenttrace", "adapters", "hooks", "tools")

# Module-level numbers that do not shape how work runs. Each says why; anything else belongs in
# agentkit/tunables.py. An entry that no longer exists fails too, so the list cannot rot.
NOT_TUNABLES = {
    "agentkit/modelfacts.py:FACTS_LOCK_WAIT_S": "lock plumbing of a local file",
    "agentkit/modelfacts.py:FACTS_LOCK_RETRY_S": "lock plumbing of a local file",
    "agentkit/admission.py:DECREASE_TOO_SMALL_STEP": "the step size of the admission learner, not a value it learns",
    "agentkit/admission.py:DECREASE_TOO_LARGE_STEP": "the step size of the admission learner, not a value it learns",
    "agentkit/admission.py:STABLE_GROWTH_FACTOR": "the step size of the admission learner, not a value it learns",
    "agentkit/notify.py:TIMEOUT_S": "transport to a notification command, outside the work",
    "agentkit/panes.py:ARGV_LIMIT": "the operating system's argv limit",
    "agentkit/rexui.py:STATUS_TITLE_BYTES": "Rex's own limit on a status title",
    "agentkit/rexui.py:STATUS_MSG_BYTES": "Rex's own limit on a status message",
    "agentkit/panes.py:POLL_S": "how often a wait looks, not how long it waits",
    "agentkit/settings.py:VERSION": "a file format version",
    "ageha/chat.py:INITIAL_LIMIT": "screen: messages shown at start",
    "ageha/chatlog.py:SCHEMA_VERSION": "a file format version",
    "ageha/fleet.py:SUBAGENT_IDLE_S": "screen: when an idle subagent leaves the list",
    "ageha/tui.py:REFRESH_S": "screen refresh",
    "ageha/tui.py:TICK_S": "screen refresh",
    "ageha/tui.py:SIDE_WIDTH": "screen layout",
    "agenthygiene/budget.py:MAX_DEPTH": "the instruction files' include format",
    "agenttrace/otlp.py:TIMEOUT_S": "transport to the trace server, outside the work",
    "adapters/anthropic_proxy.py:TIMEOUT": "transport of the local model proxy",
    # Gates: their parameters change only with the person's approval (AGENTS.md), a safety boundary of D-0044.
    "hooks/decisions_notice.py:MAX_CHARS": "gate",
    "hooks/decisions_notice.py:LINE_CHARS": "gate",
    "hooks/edit_check.py:MAX_REASON": "gate",
    "hooks/japanese_gate.py:JP_RATIO": "gate",
    "hooks/japanese_gate.py:MIN_LETTERS": "gate",
    "hooks/verify_gate.py:MAX_BLOCKS": "gate",
    "hooks/verify_gate.py:TAIL_LINES": "gate",
}


def numeric_constants() -> set[str]:
    """`path:NAME` of every module-level UPPER_CASE name bound to a number (or arithmetic on numbers)."""
    found = set()
    for pkg in PACKAGES:
        for f in sorted((ROOT / pkg).glob("*.py")):
            if f.name.startswith("test_"):
                continue
            for n in ast.parse(f.read_text()).body:
                if isinstance(n, ast.Assign):
                    pairs = [p for t in n.targets for p in _pairs(t, n.value)]
                elif isinstance(n, ast.AnnAssign) and n.value is not None:
                    pairs = _pairs(n.target, n.value)
                else:
                    continue
                for name, v in pairs:
                    if re.fullmatch(r"[A-Z][A-Z0-9_]*", name) and _numeric(v):
                        found.add(f"{f.relative_to(ROOT)}:{name}")
    return found


def _pairs(target: ast.expr, value: ast.expr) -> list[tuple[str, ast.expr]]:
    """(name, value) bound by one assignment, unpacking `A, B = 1, 3`."""
    if isinstance(target, ast.Name):
        return [(target.id, value)]
    if isinstance(target, (ast.Tuple, ast.List)):
        if isinstance(value, (ast.Tuple, ast.List)) and len(value.elts) == len(target.elts):
            return [p for t, v in zip(target.elts, value.elts) for p in _pairs(t, v)]
        return [p for t in target.elts for p in _pairs(t, value)]
    return []


def _numeric(v: ast.expr) -> bool:
    nodes = list(ast.walk(v))
    return (any(isinstance(c, ast.Constant) and type(c.value) in (int, float) for c in nodes)
            and all(isinstance(c, (ast.Constant, ast.BinOp, ast.UnaryOp, ast.operator, ast.unaryop)) for c in nodes))


class ConstantLintTest(unittest.TestCase):
    def test_no_module_adds_a_fixed_runtime_number(self):
        extra = numeric_constants() - set(NOT_TUNABLES)
        self.assertEqual(extra, set(), "a number that shapes how work runs is a tunable: register it in "
                                       "agentkit/tunables.py and read it with tunables.value(); if it does not "
                                       "shape the work, add it to NOT_TUNABLES with the reason")

    def test_the_exception_list_names_only_constants_that_exist(self):
        self.assertEqual(set(NOT_TUNABLES) - numeric_constants(), set())

    def test_the_lint_sees_a_new_constant(self):
        with tempfile.TemporaryDirectory() as d, mock.patch(__name__ + ".ROOT", Path(d)):
            (Path(d) / "agentkit").mkdir()
            (Path(d) / "agentkit" / "x.py").write_text(
                "ROUNDS = 2 * 4\nNAME = 'a'\nlower = 3\nSTEP, ROADMAP = 1, 3\nWAIT: float = 0.5\nA = B = 7\n")
            self.assertEqual(numeric_constants(), {f"agentkit/x.py:{n}" for n in ("ROUNDS", "STEP", "ROADMAP",
                                                                                 "WAIT", "A", "B")})


class RegistryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": str(self.dir)})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_every_starting_value_is_inside_its_rail(self):
        for t in tunables.REGISTRY.values():
            self.assertTrue(t.rail[0] <= t.start <= t.rail[1], t.name)
            self.assertEqual(tunables.value(t.name), t.start, t.name)

    def test_a_learned_value_replaces_the_start_and_is_audited_with_its_evidence(self):
        self.assertEqual(tunables.learn("round_rail", 12, "p90 of 40 merged tasks: 11 rounds", samples=40), 12)
        self.assertEqual(tunables.value("round_rail"), 12)
        (entry,) = tunables.audit("round_rail")
        self.assertEqual((entry["old"], entry["new"], entry["samples"]), (8, 12, 40))
        self.assertIn("p90", entry["evidence"])
        tunables.learn("round_rail", 10, "later", samples=40)
        self.assertEqual([e["new"] for e in tunables.audit("round_rail")], [12, 10])  # append-only

    def test_a_value_never_leaves_its_rail(self):
        lo, hi = tunables.REGISTRY["round_rail"].rail
        self.assertEqual(tunables.learn("round_rail", 10_000, "runaway", samples=99), hi)
        (self.dir / "tunables.json").write_text(json.dumps({"round_rail": -5}))  # edited by hand
        self.assertEqual(tunables.value("round_rail"), lo)

    def test_one_observation_or_no_evidence_moves_nothing(self):
        with self.assertRaises(ValueError):
            tunables.learn("round_rail", 12, "one task", samples=1)
        with self.assertRaises(ValueError):
            tunables.learn("round_rail", 12, " ", samples=40)
        self.assertEqual(tunables.value("round_rail"), 8)
        self.assertEqual(tunables.audit(), [])

    def test_a_broken_or_foreign_file_falls_back_to_the_starting_values(self):
        (self.dir / "tunables.json").write_text("{not json")
        self.assertEqual(tunables.value("rest_s"), 1800)
        (self.dir / "tunables.json").write_text('{"rest_s": NaN}')
        self.assertEqual(tunables.value("rest_s"), 1800)
        (self.dir / "tunables.json").write_text(json.dumps({"rest_s": True, "nope": 3}))
        self.assertEqual(tunables.learned(), {})

    def test_the_redesign_budgets_are_tunables(self):
        from agentkit import task as taskmod
        self.assertNotIn("STEP_REDESIGNS", vars(taskmod))
        tunables.learn("step_redesigns", 2, "steps merged after a second redesign in 6 of 6 cases", samples=6)
        self.assertEqual(tunables.value("step_redesigns"), 2)

    def test_an_agent_call_without_a_timeout_takes_the_tunable(self):
        from agentkit import runtimes
        tunables.learn("agent_timeout_s", 7200, "long calls finished in 7000 s", samples=9)
        with mock.patch.dict(os.environ, {"AGENTKIT_AGENT_TIMEOUT": ""}):
            self.assertEqual(runtimes.Request("p", Path("."), Path("l")).timeout_s, 7200)

    def test_the_number_of_tasks_running_at_once_is_a_tunable(self):
        from agentkit import events
        t = tunables.REGISTRY["max_running_tasks"]
        self.assertEqual((t.start, t.rail), (8, (1, 64)))
        self.assertEqual(tunables.value("max_running_tasks"), 8)
        tunables.learn("max_running_tasks", 12, "12 tasks ran at once within the endpoints' capacity", samples=9)
        self.assertEqual(tunables.value("max_running_tasks"), 12)
        self.assertTrue({"queued", "dequeued"} <= events.TYPES)

    def test_the_pipeline_reads_the_learned_value(self):
        from agentkit import task as taskmod
        tunables.learn("rest_s", 600, "limits reset within 10 minutes in 9 cases", samples=9)
        self.assertEqual(taskmod._back_at("rate limited", 1000.0), 1600.0)


if __name__ == "__main__":
    unittest.main()
