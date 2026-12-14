"""Roadmap adaptive/S1: the queue starts as many tasks per endpoint as admission has learned it can serve."""

import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
from agentkit import admission, modelfacts, queue, registry  # noqa: E402
from test_queue import Fixture  # noqa: E402

TEAM = {"implementer": "impl", "contract": "claude", "reviewer": "claude", "architect": "codex"}


class QueueCapacity(Fixture):
    """`impl` has concurrency 2 in models.test.json; its scope is not shared with any other model."""

    def setUp(self):
        super().setUp()
        self.set_max(10)
        self.models = registry.load()
        self.scope = modelfacts.scope(self.models["impl"])

    def learn(self, scope: str, limit: int) -> None:
        """Admission state with `limit` for `scope`, written by admission itself (its slot is released)."""
        with admission.slot(scope, limit, 5.0):
            pass

    def test_g1_without_admission_state_caps_are_the_configured_concurrency(self):
        cap = queue._capacity(self.models)
        self.assertEqual(cap[self.scope], 2)
        self.assertEqual(cap, {modelfacts.scope(m): m.concurrency for m in self.models.values()})
        self.task("T-1", team=TEAM)
        self.task("T-2", team=TEAM)
        self.add()
        self.assertEqual(self.fill(), [])

    def test_g2_a_learned_limit_above_the_configured_concurrency_starts_a_third_task(self):
        self.learn(self.scope, 3)
        self.assertEqual(queue._capacity(self.models)[self.scope], 3)
        self.task("T-1", team=TEAM)
        self.task("T-2", team=TEAM)
        self.assertNotIn("impl", queue.busy_models("T-none"))
        a = self.add()
        self.assertEqual(self.fill(), [a])
        self.assertEqual(self.entry(a)["cast"]["implementer"], "impl")
        self.assertIn("impl", queue.busy_models("T-none"))  # two tasks and the starting entry fill it
        self.add()
        self.assertEqual(self.fill(), [])

    def test_g2_a_learned_limit_of_one_stops_a_second_task(self):
        self.learn(self.scope, 1)
        self.assertEqual(queue._capacity(self.models)[self.scope], 1)
        self.task("T-1", team=TEAM)
        self.assertIn("impl", queue.busy_models("T-none"))
        self.add()
        self.assertEqual(self.fill(), [])

    def test_g3_state_for_a_scope_no_model_uses_is_ignored(self):
        self.learn("claude-code:nobody", 7)
        cap = queue._capacity(self.models)
        self.assertNotIn("claude-code:nobody", cap)
        self.assertEqual(cap, {modelfacts.scope(m): m.concurrency for m in self.models.values()})

    def test_unreadable_admission_state_keeps_the_configured_caps(self):
        configured = queue._capacity(self.models)
        self.learn(self.scope, 3)
        for err in (OSError("disk"), ValueError("bad"), admission.Timeout("busy")):
            with self.subTest(err=type(err).__name__), mock.patch.object(admission, "status", side_effect=err):
                self.assertEqual(queue._capacity(self.models), configured)

    def test_the_queue_writes_no_admission_state(self):
        self.task("T-1", team=TEAM)
        self.add()
        self.fill()
        queue._capacity(self.models)
        self.assertFalse((self.facts / "admission").exists())


if __name__ == "__main__":
    unittest.main()
