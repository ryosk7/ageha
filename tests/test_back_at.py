"""_back_at reads the reset time a limit message prints; a reset in the current minute is the one passing now."""

import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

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


class BackAtDateTest(unittest.TestCase):
    """A limit message that names a date is read as that date, in local time."""

    tearDown = BackAtTest.tearDown

    def setUp(self):
        BackAtTest.setUp(self)  # the same fixed TZ
        self.now = time.mktime((2026, 12, 14, 4, 54, 57, 0, 0, -1))

    @staticmethod
    def on(y, mo, d, h, mi):
        return time.mktime((y, mo, d, h, mi, 0, 0, 0, -1))

    def test_the_codex_message_is_its_date(self):  # G1
        msg = "You've hit your usage limit. Upgrade to Pro or try again at Dec 19th, 2026 5:41 AM."
        self.assertEqual(taskmod._back_at(msg, self.now), self.on(2026, 12, 19, 5, 41))

    def test_noon_and_midnight(self):  # G2
        self.assertEqual(taskmod._back_at("try again at Jan 2nd, 2027 12:05 PM", self.now), self.on(2027, 1, 2, 12, 5))
        self.assertEqual(taskmod._back_at("try again at Jan 2nd, 2027 12:05 AM", self.now), self.on(2027, 1, 2, 0, 5))

    def test_case_and_24_hour_and_no_suffix(self):
        self.assertEqual(taskmod._back_at("TRY AGAIN AT DEC 1, 2026 17:30", self.now), self.on(2026, 12, 1, 17, 30))

    def test_a_date_in_the_past_is_not_moved_a_day(self):
        self.assertEqual(taskmod._back_at("try again at Dec 14th, 2026 4:00 AM", self.now), self.on(2026, 12, 14, 4, 0))

    def test_an_unknown_month_falls_through(self):
        with mock.patch.object(taskmod.tunables, "value", return_value=3600):
            self.assertEqual(taskmod._back_at("try again at Foo 19th, 2026 5:41 AM", self.now), self.now + 3600)

    def test_undated_messages_are_unchanged(self):  # G3
        self.assertEqual(taskmod._back_at("try again at 5:41 AM", self.now), self.on(2026, 12, 14, 5, 41))
        self.assertEqual(taskmod._back_at("Resets in 1h", self.now), self.now + 3600)


if __name__ == "__main__":
    unittest.main()
