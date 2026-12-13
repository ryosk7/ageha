"""A pinned role always takes its model (D-0057): task_started records the cast and the roles pinned below the prior."""

import json
import sqlite3
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from test_task import RepoFixture  # noqa: E402


class PinBelowPriorTest(RepoFixture):
    def started(self, task_id: str) -> dict:
        con = sqlite3.connect(self.state / "events.db")
        try:
            rows = con.execute("SELECT payload FROM events WHERE task_id = ? AND type = 'task_started'",
                               (task_id,)).fetchall()
        finally:
            con.close()
        self.assertEqual(len(rows), 1)
        return json.loads(rows[0][0])

    def test_a_below_prior_architect_pin_is_cast_and_recorded(self):
        Path(self.env["AGEHA_MODELS_OVERLAY"]).write_text(json.dumps({"roles": {"architect": "impl"}}))
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        _, r = self.run_task()
        started = self.started(r["task"])
        team = self.task_state(r)["team"]
        self.assertEqual(team["architect"], "impl")
        self.assertEqual(started["cast"], team)
        self.assertEqual(started["below_prior"], ["architect"])

    def test_without_pins_no_role_is_below_prior(self):
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        _, r = self.run_task()
        started = self.started(r["task"])
        self.assertEqual(started["cast"], self.task_state(r)["team"])
        self.assertEqual(started["below_prior"], [])


if __name__ == "__main__":
    unittest.main()
