"""D-0057: a pinned model always takes its role, whatever its scores; a model never reviews its own work.

The role needs are a starting prior for the derived choice, never a refusal of a pin: a cast that lands below
a prior starts the task all the same, and the task_started event records the cast and the prior it beat."""

import json
import sqlite3
import sys
import unittest
from contextlib import closing
from pathlib import Path

from test_task import RepoFixture

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from agentkit import fit, registry  # noqa: E402


def models(**profiles) -> dict:
    return {n: registry._model(n, {"runtime": "claude-code", **p}) for n, p in profiles.items()}


class PinPriorFitTest(unittest.TestCase):
    """Pins beat the needs (G1); a model never reviews its own work; the derived reviewer is never the
    implementer (G3); the architect is never the contract reviewer (G4)."""

    def setUp(self):
        self.ms = models(
            weak={"family": "f-weak", "reasoning": 1, "calibration": 1, "structured": 1, "tool_use": 1, "cost": 0},
            strong_a={"family": "f-a", "reasoning": 3, "calibration": 3, "structured": 3, "tool_use": 3, "cost": 2},
            strong_b={"family": "f-b", "reasoning": 3, "calibration": 2, "structured": 3, "tool_use": 3, "cost": 2},
        )

    def test_a_below_needs_model_takes_every_pinnable_role(self):
        # G1: a below-needs model can be pinned to every pinnable role and is returned. One model cannot hold
        # implement and review at once (a model never reviews its own work), so one pin per role.
        field = {"implement": "implementer", "contract": "contract", "review": "reviewer", "architect": "architect"}
        for role in field:
            with self.subTest(role=role):
                cast = fit.team(self.ms, {role: "weak"})
                self.assertEqual(getattr(cast, field[role]).name, "weak")
        # chief: a pin is honoured whatever its scores and whatever the chat bot's own needs ask for
        self.assertEqual(fit.chief(self.ms, {"chief": "weak"}).name, "weak")
        self.assertEqual(fit.chief(self.ms, {"chief": "weak"}, bot_needs={"tool_use": 3}).name, "weak")

    def test_a_model_never_reviews_its_own_work(self):
        # Both pins named: refused wherever the cast is resolved, so fit.implementer reports it too
        # (ageha/compete.py calls it before fit.team).
        pins = {"implement": "strong_a", "review": "strong_a"}
        for call in (lambda: fit.team(self.ms, pins), lambda: fit.implementer(self.ms, pins)):
            with self.assertRaises(fit.NoModel) as ctx:
                call()
            self.assertIn("its own work", str(ctx.exception))
        # The derived implementer: a pinned reviewer that lands on the model that implements is refused too.
        solo = models(impl={"family": "f1", "reasoning": 1, "calibration": 2, "structured": 2, "tool_use": 2, "cost": 0},
                      judge={"family": "f2", "reasoning": 3, "calibration": 3, "structured": 3, "tool_use": 2})
        with self.assertRaises(fit.NoModel) as ctx:
            fit.team(solo, {"review": "impl"})
        self.assertIn("its own work", str(ctx.exception))

    def test_the_derived_reviewer_is_never_the_implementer(self):
        # G3: two models of one family and no other able reviewer: the derived reviewer is the other model
        # of that family, because a model never reviews its own work.
        fam = models(first={"family": "f", "reasoning": 3, "calibration": 3, "structured": 3, "tool_use": 2, "cost": 0},
                     second={"family": "f", "reasoning": 3, "calibration": 2, "structured": 3, "tool_use": 2, "cost": 2})
        cast = fit.team(fam, {"implement": "first"})
        self.assertEqual(cast.implementer.name, "first")
        self.assertEqual(cast.reviewer.name, "second")

    def test_no_other_model_can_review(self):
        solo = models(impl={"family": "f1", "reasoning": 3, "calibration": 3, "structured": 3, "tool_use": 3, "cost": 0},
                      other={"family": "f2", "reasoning": 1, "calibration": 1, "structured": 1, "tool_use": 2, "cost": 0})
        with self.assertRaises(fit.NoModel) as ctx:
            fit.team(solo, {"implement": "impl"})
        self.assertIn("no model can take the role review", str(ctx.exception))

    def test_the_architect_is_never_the_contract_reviewer(self):
        # G4: the rule holds for a derived and for a pinned contract reviewer alike.
        with self.assertRaises(fit.NoModel) as ctx:
            fit.team(self.ms, {"architect": "strong_a"})  # strong_a is the derived contract reviewer
        self.assertIn("its own amendment", str(ctx.exception))
        with self.assertRaises(fit.NoModel) as ctx:
            fit.team(self.ms, {"contract": "strong_b", "architect": "strong_b"})
        self.assertIn("its own amendment", str(ctx.exception))


class TaskStartedCastTest(RepoFixture):
    """G5: a below-needs pin starts the task; the cast and the prior it beat are on the task_started event."""

    def setUp(self):
        super().setUp()
        # The pinned "impl" model answers through the claude wrapper: FAKE_ROLE=implement would answer every
        # call as an implementation, but the same model also reviews the contract (the --json-schema prompt).
        self.env["AGENTKIT_IMPLEMENTER"] = str(Path(self.tmp.name) / "bin" / "claude")
        self.ov_path = Path(self.tmp.name) / "models.local.json"

    def test_task_started_records_cast_and_below_prior(self):
        # Pin contract to the implementer's model, whose reasoning 1 is below the role need of 3: before
        # D-0057 this raised NoModel and the task never started.
        self.ov_path.write_text(json.dumps({"roles": {"contract": "impl"}}))
        self.script("implement-1.sh", "printf 'def div(a, b):\\n    return a // b\\n' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (0, "merged"), r)
        with closing(sqlite3.connect(str(self.state / "events.db"))) as db:
            rows = db.execute("SELECT seq, type, payload FROM events WHERE task_id = ? ORDER BY seq",
                              (r["task"],)).fetchall()
        self.assertTrue(rows, "no events recorded")
        self.assertEqual(rows[0][1], "task_started")
        started = json.loads(rows[0][2])
        self.assertEqual(started["cast"], {"implement": "impl", "contract": "impl",
                                           "review": "claude", "architect": "claude"})
        self.assertEqual(started["below_prior"], ["contract"])
        self.assertEqual(rows[-1][1], "merged")  # the event-type sequence is unchanged
