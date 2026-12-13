"""Roadmap team/S8 (D-0058 item 2): a priority review is also due once a day, at a tunable interval (D-0044)."""

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from agentkit import priority, tunables  # noqa: E402
from test_priority import NOW, PriorityFixture  # noqa: E402


class DailyTest(PriorityFixture):
    def setUp(self):
        super().setUp()
        self.facts = mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": str(self.base / "facts")})
        self.facts.start()

    def tearDown(self):
        self.facts.stop()
        super().tearDown()

    def review(self, at: float) -> None:
        priority.record("r", [], 0.0, {}, now=at)

    def test_no_review_recorded_lists_daily(self):
        self.assertEqual(priority.daily(NOW), ["daily"])

    def test_daily_follows_the_last_review(self):
        interval = tunables.value("priority_daily_s")
        self.assertEqual(interval, 86400)
        self.review(NOW - interval - 1)
        self.assertEqual(priority.daily(NOW), ["daily"])
        self.review(NOW - interval + 1)
        self.assertEqual(priority.daily(NOW), [])

    def test_interval_is_the_tunable(self):
        tunables.learn("priority_daily_s", 7200, "test evidence", samples=100, now=NOW)
        self.assertEqual(tunables.value("priority_daily_s"), 7200)
        self.review(NOW - 7201)
        self.assertEqual(priority.daily(NOW), ["daily"])
        self.review(NOW - 7199)
        self.assertEqual(priority.daily(NOW), [])

    def test_interval_read_through_tunables_value(self):
        self.review(NOW - 100)
        with mock.patch.object(tunables, "value", return_value=50) as value:
            self.assertEqual(priority.daily(NOW), ["daily"])
        value.assert_called_with("priority_daily_s")


if __name__ == "__main__":
    unittest.main()
