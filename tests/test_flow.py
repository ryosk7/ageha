"""Roadmap adaptive/S4: `ageha flow` measures lead time, time per phase, send-backs and the bottleneck from the
event log; the wait for the person is counted on its own, never as a phase's time."""

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from ageha import cli  # noqa: E402
from agentkit import events, flow, store  # noqa: E402
from agentkit.store import Task  # noqa: E402

T0 = 1_800_000_000.0


def ev(type_: str, ts: float, **payload) -> events.Event:
    return events.Event("t", 0, ts, type_, payload)


def step(kind: str, ts: float) -> events.Event:
    return ev("step", ts, kind=kind)


G1 = [step("contract", 0), step("implement", 60), step("review", 360), ev("merged", 420)]
G4 = [step("contract", 0), step("implement", 60), step("review", 360), step("merge", 420),
      ev("needs_human", 425, reasons=["policy"]), ev("approved", 86825), step("merge", 86825), ev("merged", 86830)]


class PhasesTest(unittest.TestCase):
    def test_g1_each_step_runs_to_the_next(self):
        self.assertEqual(flow.phases(G1), {"contract": 60, "implement": 300, "review": 60})

    def test_g4_the_wait_for_the_person_is_not_a_phase(self):
        p = flow.phases(G4)
        self.assertEqual(p["merge"], 10)
        self.assertEqual(p["waiting_human"], 86400)
        self.assertEqual(p["implement"], 300)

    def test_last_open_phase_ends_at_the_last_event(self):
        p = flow.phases([step("implement", 0), ev("implemented", 50), ev("verified", 80)])
        self.assertEqual(p, {"implement": 80})

    def test_gate_failure_wait_ends_at_stopped(self):
        p = flow.phases([step("merge", 0), ev("needs_human", 5, gate_failure=True), ev("stopped", 905, reason="x")])
        self.assertEqual(p, {"merge": 5, "waiting_human": 900})

    def test_wait_without_an_end_runs_to_the_last_event(self):
        p = flow.phases([step("merge", 0), ev("needs_human", 5, held=True), ev("synced", 105)])
        self.assertEqual(p, {"merge": 5, "waiting_human": 100})

    def test_no_phase_is_open_after_approved(self):
        p = flow.phases([step("verify", 0), ev("approved", 10), ev("synced", 1000)])
        self.assertEqual(p, {"verify": 10})

    def test_any_step_kind_is_a_phase(self):
        self.assertEqual(flow.phases([step("ci", 0), ev("merged", 30)]), {"ci": 30})

    def test_empty(self):
        self.assertEqual(flow.phases([]), {})


class SummaryTest(unittest.TestCase):
    """Events are written to a temp store.ROOT with time.time patched; nothing touches the real state dirs."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state"
        self.root = mock.patch.object(store, "ROOT", self.state)
        self.root.start()
        self.tasks = []

    def tearDown(self):
        self.root.stop()
        self.tmp.cleanup()

    def task(self, tid: str, evs: list[events.Event], rounds: int = 1) -> None:
        for e in evs:
            with mock.patch.object(events.time, "time", return_value=T0 + e.ts):
                events.append(tid, e.type, **e.payload)
        self.tasks.append(Task(id=tid, repo="r", base="main", base_sha="s", mode="local", title=tid,
                               rounds=[{}] * rounds))

    def test_empty(self):
        sm = flow.summary([], T0)
        self.assertEqual(sm["merged"], 0)
        self.assertEqual(sm["stopped"], {})
        self.assertEqual(sm["lead_time_s"], {"median": 0, "p90": 0})
        self.assertEqual(sm["phase_s"], {})
        self.assertIsNone(sm["bottleneck"])
        self.assertEqual(sm["rounds_per_merged"], 0)

    def test_g1_lead_time_without_queued(self):
        self.task("a", [ev("task_started", 0), *G1])
        sm = flow.summary(self.tasks, T0)
        self.assertEqual(sm["merged"], 1)
        self.assertEqual(sm["lead_time_s"]["median"], 420)
        self.assertEqual(sm["phase_s"], {"contract": 60, "implement": 300, "review": 60})

    def test_lead_time_starts_at_queued(self):
        self.task("a", [ev("queued", 0), ev("task_started", 100), step("implement", 100), ev("merged", 400)])
        self.assertEqual(flow.summary(self.tasks, T0)["lead_time_s"]["median"], 400)

    def test_g4_bottleneck_and_waiting_human(self):
        self.task("a", [ev("task_started", 0), *G4])
        sm = flow.summary(self.tasks, T0)
        self.assertEqual(sm["bottleneck"], "implement")
        self.assertEqual(sm["waiting_human_s"], 86400)
        self.assertNotIn("waiting_human", sm["phase_s"])
        self.assertAlmostEqual(sum(sm["phase_share"].values()), 1.0)

    def test_g2_tasks_before_the_window_are_not_counted(self):
        self.task("old", [ev("task_started", -1000), step("review", -1000), ev("merged", 5000)])
        self.task("new", [ev("task_started", 0), step("contract", 0), step("implement", 10), ev("merged", 110)])
        sm = flow.summary(self.tasks, T0)
        self.assertEqual(sm["merged"], 1)
        self.assertEqual(sm["bottleneck"], "implement")
        self.assertNotIn("review", sm["phase_s"])

    def test_bottleneck_is_the_largest_total_over_tasks(self):
        self.task("a", [ev("task_started", 0), step("review", 0), step("implement", 100), ev("merged", 160)])
        self.task("b", [ev("task_started", 0), step("review", 0), step("implement", 100), ev("merged", 160)])
        self.task("c", [ev("task_started", 0), step("implement", 0), ev("merged", 150)])
        sm = flow.summary(self.tasks, T0)
        self.assertEqual(sm["phase_s"], {"review": 200, "implement": 270})
        self.assertEqual(sm["bottleneck"], "implement")

    def test_stops_send_backs_rounds_and_p90(self):
        self.task("a", [ev("task_started", 0), ev("contract_reviewed", 1, agree=False),
                        ev("stopped", 2, reason="contract_rejected")])
        self.task("b", [ev("task_started", 0), ev("reviewed", 1, blocking=2), ev("reviewed", 2, blocking=0),
                        ev("contract_reviewed", 3, agree=True), ev("merged", 10)], rounds=2)
        self.task("c", [ev("task_started", 0), ev("merged", 20)], rounds=1)
        self.task("d", [ev("task_started", 0), ev("merged", 30)], rounds=4)
        self.task("e", [ev("task_started", 0), ev("stopped", 5, reason="timeout")])
        sm = flow.summary(self.tasks, T0)
        self.assertEqual(sm["stopped"], {"contract_rejected": 1, "timeout": 1})
        self.assertEqual(sm["send_backs"], 2)
        self.assertEqual(sm["merged"], 3)
        self.assertEqual(sm["rounds_per_merged"], 2)
        self.assertEqual(sm["lead_time_s"], {"median": 20, "p90": 30})

    def test_summary_does_not_write_the_event_log(self):
        self.task("a", [ev("task_started", 0), *G1])
        before = [events.for_task("a")]
        flow.summary(self.tasks, T0)
        self.assertEqual([events.for_task("a")], before)

    def test_cli_json_and_text(self):
        self.task("a", [ev("task_started", 0), *G4])
        with mock.patch.object(store, "all_tasks", return_value=self.tasks), \
                mock.patch.object(cli.time, "time", return_value=T0 + 86830), \
                mock.patch.dict(os.environ, {"AGEHA_ONBOARDING": "0", "AGEHA_REX": "0"}):
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(cli.cmd_flow(["--json"]), 0)
            sm = json.loads(out.getvalue())
            self.assertEqual(sm["bottleneck"], "implement")
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(cli.main(["flow", "--days", "2"]), 0)
        text = out.getvalue()
        self.assertIn("bottleneck: implement", text)
        self.assertIn("waiting for the person: 24.0h", text)
        self.assertLess(text.index("implement"), text.index("contract"))


if __name__ == "__main__":
    unittest.main()
