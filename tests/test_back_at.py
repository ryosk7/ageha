"""_back_at reads the reset time a limit message prints; a reset in the current minute is the one passing now."""

import os
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agentkit import task as taskmod  # noqa: E402


class BackAtTest(unittest.TestCase):
    def setUp(self):
        # A fixed local zone without daylight saving (transitions are out of scope).
        self._tz = os.environ.get("TZ")
        os.environ["TZ"] = "Asia/Tokyo"
        time.tzset()

    def tearDown(self):
        if self._tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = self._tz
        time.tzset()

    @staticmethod
    def at(h, mi, s=0):
        return time.mktime((2026, 12, 13, h, mi, s, 0, 0, -1))

    def test_a_reset_in_the_current_minute_is_over(self):  # G1
        now = self.at(6, 54, 33)
        back = taskmod._back_at("You've hit your usage limit. try again at 6:54 AM", now)
        self.assertLessEqual(back, now)
        self.assertEqual(back, self.at(6, 54))

    def test_the_current_minute_at_its_first_and_last_second(self):
        for s in (0, 59):
            now = self.at(6, 54, s)
            self.assertLessEqual(taskmod._back_at("try again at 6:54 AM", now), now, s)

    def test_a_24_hour_time_in_the_current_minute_is_over(self):
        now = self.at(18, 5, 10)
        self.assertLessEqual(taskmod._back_at("try again at 18:05", now), now)

    def test_an_earlier_time_is_tomorrow(self):  # G2
        now = self.at(11, 42)
        self.assertEqual(taskmod._back_at("try again at 9:11 AM", now), self.at(9, 11) + 86400)

    def test_the_previous_minute_is_still_tomorrow(self):  # out of scope: keeps today's behaviour
        now = self.at(6, 55, 2)
        self.assertEqual(taskmod._back_at("try again at 6:54 AM", now), self.at(6, 54) + 86400)

    def test_a_later_time_is_today(self):  # G3
        now = self.at(13, 0)
        self.assertEqual(taskmod._back_at("try again at 2:12 PM", now), self.at(14, 12))
        self.assertEqual(taskmod._back_at("Resets in 2h28m51s.", now), now + 8931)


if __name__ == "__main__":
    unittest.main()
