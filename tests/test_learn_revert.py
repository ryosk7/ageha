"""`ageha learn --history` and `--revert NAME` (agentkit/learners.py; roadmap adaptive/S3): every learned change is
shown with its evidence, and a change can be rolled back, audited and held for the learners' 14-day window."""

import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from ageha import cli  # noqa: E402
from agentkit import learners, store, tunables  # noqa: E402

NOW = 2_000_000_000.0  # 2033-05-18 03:33 UTC
DAY = 86400


class LearnRevertTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._old_root = store.ROOT
        store.ROOT = self.root / "agent-task"
        self._env = mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": str(self.root / "facts")})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        store.ROOT = self._old_root
        self.tmp.cleanup()

    def cli(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(["learn", *args])
        return rc, out.getvalue(), err.getvalue()

    def two_changes(self):
        tunables.learn("agent_timeout_s", 3000, "p95 of 20 finished agent calls in 14 days: 2000 s", 20, now=NOW)
        tunables.learn("mentor_after_s", 1600, "p75 of 20 finished implement calls in 14 days: 1600 s", 20,
                       now=NOW + 60)
        tunables.learn("agent_timeout_s", 4500, "p95 of 30 finished agent calls in 14 days: 3000 s", 30,
                       now=NOW + 120)

    def test_g1_history_prints_every_change_in_order_with_its_evidence(self):
        self.two_changes()
        rc, out, _ = self.cli("--history")
        self.assertEqual(rc, 0)
        self.assertEqual(out.splitlines(), [
            "2033-05-18 03:33 agent_timeout_s: 3600 -> 3000.0 (20 samples; p95 of 20 finished agent calls in 14 "
            "days: 2000 s)",
            "2033-05-18 03:34 mentor_after_s: 900 -> 1600.0 (20 samples; p75 of 20 finished implement calls in 14 "
            "days: 1600 s)",
            "2033-05-18 03:35 agent_timeout_s: 3000 -> 4500.0 (30 samples; p95 of 30 finished agent calls in 14 "
            "days: 3000 s)",
        ])

    def test_g1_history_name_filters(self):
        self.two_changes()
        rc, out, _ = self.cli("--history", "agent_timeout_s")
        self.assertEqual(rc, 0)
        lines = out.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(all(" agent_timeout_s: " in line for line in lines), lines)
        self.assertIn("3000 -> 4500.0", lines[1])

    def test_history_of_a_tunable_without_changes_is_empty_and_of_an_unknown_name_an_error(self):
        self.assertEqual(self.cli("--history", "round_rail"), (0, "", ""))
        rc, out, err = self.cli("--history", "no_such")
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("no_such", err)

    def test_g2_revert_moves_back_to_the_last_old_value_and_is_audited(self):
        self.two_changes()
        rc, out, _ = self.cli("--revert", "agent_timeout_s")
        self.assertEqual(rc, 0)
        self.assertEqual(tunables.value("agent_timeout_s"), 3000)
        last = tunables.audit("agent_timeout_s")[-1]
        self.assertEqual((last["old"], last["new"]), (4500, 3000))
        self.assertEqual(last["evidence"], "revert of the change at 2033-05-18 03:35: p95 of 30 finished agent "
                                           "calls in 14 days: 3000 s")
        self.assertEqual(out.strip(), learners.history("agent_timeout_s")[-1])
        self.assertEqual(tunables.value("mentor_after_s"), 1600)  # other tunables stay

    def test_reverting_twice_goes_forward_again(self):
        self.two_changes()
        learners.revert("agent_timeout_s")
        learners.revert("agent_timeout_s")
        self.assertEqual(tunables.value("agent_timeout_s"), 4500)
        self.assertEqual(len(tunables.audit("agent_timeout_s")), 4)

    def test_g3_revert_without_a_change_or_of_an_unknown_name_exits_1_and_changes_nothing(self):
        for name, message in (("round_rail", "round_rail: no learned change to revert"),
                              ("no_such", "no_such")):
            rc, out, err = self.cli("--revert", name)
            self.assertEqual((rc, out), (1, ""), name)
            self.assertIn(message, err)
        self.assertEqual(tunables.audit(), [])
        self.assertEqual(tunables.learned(), {})

    def test_the_flags_exclude_each_other(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.main(["learn", "--dry-run", "--revert", "agent_timeout_s"])
        self.assertEqual(tunables.audit(), [])

    def test_g5_a_revert_holds_against_the_same_samples_for_14_days(self):
        calls = [("implement", [learners.UNNAMED], 2000.0)] * 20  # p95 2000 s * 1.5 -> 3000
        with mock.patch.object(learners, "_calls", return_value=calls), \
                mock.patch.object(learners, "_verifications", return_value=[]), \
                mock.patch.object(learners, "_merged", return_value=([], [], [])), \
                mock.patch.object(learners, "_extra_blocking_diffs", return_value=[]):
            learners.run(NOW)
            self.assertEqual(tunables.value("agent_timeout_s"), 3000)
            learners.revert("agent_timeout_s", now=NOW)
            self.assertEqual(tunables.value("agent_timeout_s"), 3600)
            n = len(tunables.audit("agent_timeout_s"))

            for dry_run in (False, True):
                (line,) = [x for x in learners.run(NOW, dry_run=dry_run) if x.startswith("agent_timeout_s")]
                self.assertIn("reverted at", line)
                self.assertEqual(line, "agent_timeout_s: unchanged at 3600 (reverted at 2033-05-18 03:33; held "
                                       "until 2033-06-01 03:33)")
                self.assertEqual(tunables.value("agent_timeout_s"), 3600)
                self.assertEqual(len(tunables.audit("agent_timeout_s")), n)

            (line,) = [x for x in learners.run(NOW + 14 * DAY + 1) if x.startswith("agent_timeout_s")]
            self.assertIn(learners.MOVED, line)
            self.assertEqual(tunables.value("agent_timeout_s"), 3000)
            self.assertEqual(len(tunables.audit("agent_timeout_s")), n + 1)

    def test_a_learned_change_after_a_revert_ends_the_hold(self):
        tunables.learn("agent_timeout_s", 3000, "first", 20, now=NOW - 2 * DAY)
        learners.revert("agent_timeout_s", now=NOW - DAY)
        tunables.learn("agent_timeout_s", 5000, "later", 20, now=NOW - 60)
        calls = [("implement", [learners.UNNAMED], 2000.0)] * 20
        with mock.patch.object(learners, "_calls", return_value=calls):
            (line,) = [x for x in learners.run(NOW, dry_run=True) if x.startswith("agent_timeout_s")]
        self.assertIn("would move 5000 -> 3000", line)


if __name__ == "__main__":
    unittest.main()
