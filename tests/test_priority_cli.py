"""Roadmap team/S8 (D-0064): a due priority review also asks which constraint costs the most now, with the flow
numbers as evidence on stderr; stdout stays the moment lines."""

import io
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from ageha import cli  # noqa: E402
from agentkit import flow, priority, store  # noqa: E402

QUESTION = "Design question: which constraint costs the most now, and is it still needed? (D-0064)\n"
MOMENT = "step merged: team/S8 (abc1234)"
NOW = 1_800_000_000.0
WEEK = 604800.0


class PriorityQuestionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.state = base / "state"
        patches = [
            mock.patch.dict(os.environ, {"AGENTKIT_STATE_DIR": str(self.state),
                                         "XDG_CONFIG_HOME": str(base / "config"),
                                         "AGEHA_SETTINGS_DIR": str(base / "settings"),
                                         "AGEHA_ONBOARDING": "0", "AGEHA_REX": "0"}),
            mock.patch.object(store, "ROOT", self.state),
            mock.patch.object(cli, "_decision_dirs", return_value=[]),
            mock.patch.object(flow, "lines", return_value=["merged 2 of 3 tasks", "median 1h"]),
            mock.patch("time.time", return_value=NOW),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def main(self, *argv, moments=(MOMENT,), summary=None):
        out, err = io.StringIO(), io.StringIO()
        due = mock.patch.object(priority, "due", return_value=(list(moments), 0.0, {}))
        record = mock.patch.object(priority, "record")
        sm = mock.patch.object(flow, "summary", **(summary or {"return_value": {"tasks": 3}}))
        with redirect_stdout(out), redirect_stderr(err), due, record, sm as summ:
            rc = cli.main(["priority", *argv])
        self.summary = summ
        return rc, out.getvalue(), err.getvalue()

    def test_due_moment_asks_the_question_with_flow_lines_on_stderr(self):  # G1
        rc, out, err = self.main()
        self.assertEqual((rc, out), (0, MOMENT + "\n"))
        self.assertEqual(err, QUESTION + "  merged 2 of 3 tasks\n  median 1h\n")
        self.summary.assert_called_once_with([], NOW - WEEK)  # the last 7 days, not a later or longer window
        flow.lines.assert_called_once_with({"tasks": 3}, 7)

    def test_flow_window_is_the_one_ageha_flow_shows(self):
        self.main()
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(flow, "summary", return_value={"tasks": 3}) as summ:
            self.assertEqual(cli.main(["flow"]), 0)
        self.assertEqual(summ.call_args, self.summary.call_args)
        self.assertEqual(flow.lines.call_args_list[0], flow.lines.call_args_list[1])

    def test_none_due_asks_nothing(self):  # G1
        rc, out, err = self.main(moments=())
        self.assertEqual((rc, out, err), (0, "No priority review is due.\n", ""))
        self.summary.assert_not_called()

    def test_flow_failure_writes_one_line_and_keeps_exit_code(self):
        rc, out, err = self.main(summary={"side_effect": sqlite3.OperationalError("database is locked")})
        self.assertEqual((rc, out), (0, MOMENT + "\n"))
        self.assertEqual(err, QUESTION + "  (flow numbers unavailable: database is locked)\n")

    def test_done_prints_as_before(self):  # G2
        rc, out, err = self.main("done", "nothing to reorder")
        self.assertEqual((rc, out, err), (0, MOMENT + "\nRecorded.\n", ""))
        self.summary.assert_not_called()


if __name__ == "__main__":
    unittest.main()
