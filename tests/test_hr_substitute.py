"""team/S3: when the role pins break independence, the review / architect pin is cast as a temporary substitute
instead of stopping the task, and the substitution is said (agentkit/task.py _available_cast, _queued_cast)."""

import io
import json
import os
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
from agentkit import events, fit, queue  # noqa: E402
from agentkit import spec as specmod  # noqa: E402
from agentkit import task as taskmod  # noqa: E402
from test_queue import SPEC, Fixture  # noqa: E402

ABLE = {"reasoning": 3, "calibration": 3, "structured": 3, "tool_use": 3, "concurrency": 4}
ALL_A = {"implement": "A", "review": "A", "contract": "A", "architect": "A"}
REVIEW_MSG = ("ageha: role 'review' is pinned to 'A', which is the same model as the implementer 'A'; "
              "a model never reviews its own work")
ARCHITECT_MSG = "ageha: role 'architect' is pinned to 'A', which also reviews the spec; a model never reviews its own amendment"
_name = taskmod._name
G1_LINES = [f"review pinned to A: substituted by B ({REVIEW_MSG})",
            f"architect pinned to A: substituted by B ({ARCHITECT_MSG})"]


class Case(Fixture):
    """Temp state, repo, registry and overlay (test_queue.Fixture); models A and B, both able in every role."""

    def setUp(self):
        super().setUp()
        self.models(B={"runtime": "codex-cli", "family": "fb", **ABLE})

    def models(self, **extra):
        self.registry({"A": {"runtime": "claude-code", "family": "fa", "cost": 0, **ABLE}, **extra})

    def overlay(self, **data):
        (self.base / "models.local.json").write_text(json.dumps(data))

    def names(self, cast):
        return taskmod._cast_names(cast)


class AvailableCastTest(Case):
    def test_g1_conflicting_review_and_architect_pins_are_substituted(self):
        self.overlay(roles=ALL_A)
        cast = taskmod._available_cast()
        self.assertEqual(self.names(cast), {"implementer": "A", "contract": "A", "reviewer": "B", "architect": "B"})
        self.assertEqual(taskmod.last_substitutions, G1_LINES)

    def test_g2_with_self_review_allowed_the_pins_hold(self):
        self.overlay(roles=ALL_A, independence="session")
        taskmod.last_substitutions = ["stale"]
        cast = taskmod._available_cast()
        self.assertEqual(set(self.names(cast).values()), {"A"})
        self.assertEqual(taskmod.last_substitutions, [])

    def test_g3_no_other_reviewer_raises_the_original_nomodel(self):
        self.models(B={"runtime": "codex-cli", "family": "fb", "tool_use": 3})  # B can neither review nor amend
        self.overlay(roles=ALL_A)
        with self.assertRaises(fit.NoModel) as cm:
            taskmod._available_cast()
        self.assertEqual(str(cm.exception), REVIEW_MSG)
        self.assertEqual(taskmod.last_substitutions, [])

    def test_g4_implement_and_contract_pins_are_never_dropped(self):
        # B is the only other model; it may not implement or judge in place of A, the pins stay
        self.overlay(roles=ALL_A)
        cast = taskmod._available_cast()
        self.assertEqual((cast.implementer.name, cast.contract.name), ("A", "A"))
        self.assertFalse(any(line.startswith(("implement", "contract")) for line in taskmod.last_substitutions))

    def test_i_only_the_architect_pin_conflicts_the_review_pin_holds(self):
        # Q implements, reviews and can architect; C reviews (and, as the only other model, takes the architect)
        self.registry({"Q": {"runtime": "claude-code", "family": "fq", "cost": 0, **ABLE},
                       "C": {"runtime": "codex-cli", "family": "fc", **ABLE}})
        self.overlay(roles={"implement": "Q", "review": "C", "contract": "Q", "architect": "Q"})
        with mock.patch.object(fit, "team", wraps=fit.team) as team:
            cast = taskmod._available_cast()
        self.assertEqual((cast.reviewer.name, cast.architect.name), ("C", "C"))
        # all pins, then review set aside (still fails on the architect), then architect only: review C kept
        self.assertEqual([c.args[1].get("review") for c in team.call_args_list], ["C", None, "C"])
        self.assertEqual(taskmod.last_substitutions, [
            "architect pinned to Q: substituted by C (ageha: role 'architect' is pinned to "
            "'Q', which also reviews the spec; a model never reviews its own amendment)"])

    def test_ii_a_pin_to_no_such_model_stops_with_no_retry(self):
        self.overlay(roles={"implement": "A", "review": "no-such-model"})
        with mock.patch.object(fit, "team", wraps=fit.team) as team, self.assertRaises(fit.NoModel) as cm:
            taskmod._available_cast()
        self.assertIn("'no-such-model', which is unknown or disabled", str(cm.exception))
        self.assertEqual(team.call_count, 0)
        self.assertEqual(taskmod.last_substitutions, [])

    def test_pins_that_hold_substitute_nothing(self):
        self.overlay(roles={"implement": "A", "review": "B"})
        taskmod.last_substitutions = ["stale"]
        cast = taskmod._available_cast()
        self.assertEqual((cast.implementer.name, cast.reviewer.name), ("A", "B"))
        self.assertEqual(taskmod.last_substitutions, [])


class QueuedCastTest(Case):
    G1_CAST = {"implementer": "A", "contract": "A", "reviewer": "B", "architect": "B"}

    def test_g6_the_reserved_substitute_is_said(self):
        self.overlay(roles=ALL_A)
        with mock.patch.object(queue, "reserved_cast", return_value=dict(self.G1_CAST)):
            cast = taskmod._queued_cast("Q-1")
        self.assertEqual(self.names(cast), self.G1_CAST)
        self.assertEqual(taskmod.last_substitutions, [
            "review pinned to A: substituted by B (reserved in the queue)",
            "architect pinned to A: substituted by B (reserved in the queue)"])

    def test_a_reserved_cast_matching_the_pins_substitutes_nothing(self):
        self.overlay(roles=ALL_A, independence="session")
        with mock.patch.object(queue, "reserved_cast", return_value={f: "A" for f in self.G1_CAST}):
            taskmod._queued_cast("Q-1")
        self.assertEqual(taskmod.last_substitutions, [])

    def test_a_resting_pinned_model_is_not_reported_as_substituted(self):
        self.overlay(roles={"implement": "A", "review": "C"})
        with mock.patch.object(queue, "reserved_cast", return_value={**self.G1_CAST, "architect": "B"}), \
                mock.patch.object(taskmod, "resting", return_value={"C": 9e9}):
            taskmod._queued_cast("Q-1")
        self.assertEqual(taskmod.last_substitutions, [])


class RunEventTest(Case):
    def test_run_records_and_says_the_substitution(self):
        self.overlay(roles=ALL_A)
        seen: dict = {}
        patches = self.fake_graph(seen)
        for p in patches:
            p.start()
        out = io.StringIO()
        try:
            with redirect_stdout(out):
                rc = taskmod.run(self.repo, specmod.parse(SPEC), "main", "local")
        finally:
            for p in reversed(patches):
                p.stop()
        self.assertEqual(rc, 0)
        self.assertEqual(seen["cast"]["reviewer"], "B")
        subs = [e for e in events.for_task(seen["task"]) if e.type == "substituted"]
        self.assertEqual([e.payload["roles"] for e in subs], [G1_LINES])
        for line in G1_LINES:
            self.assertIn(line, out.getvalue())

    def test_run_without_substitution_writes_no_event(self):
        self.overlay(roles={"implement": "A", "review": "B"})
        seen: dict = {}
        patches = self.fake_graph(seen)
        for p in patches:
            p.start()
        try:
            with redirect_stdout(io.StringIO()):
                taskmod.run(self.repo, specmod.parse(SPEC), "main", "local")
        finally:
            for p in reversed(patches):
                p.stop()
        self.assertFalse([e for e in events.for_task(seen["task"]) if e.type == "substituted"])


if __name__ == "__main__":
    unittest.main()
