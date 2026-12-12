"""Every agent's state in one place (ageha/team.py, `ageha team`, chat `/team`, watch team section)."""

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from rich.console import Console  # noqa: E402

from ageha import chat, chatlog, cli, fleet, team, tui  # noqa: E402
from agentkit import events, registry, store, task  # noqa: E402
from agentkit.registry import Model  # noqa: E402
from agentkit.store import Status, Task  # noqa: E402


def _model(name: str) -> Model:
    return Model(name=name, runtime="claude-code", family=name)


def _entry(key: str = "t1", title: str | None = None) -> fleet.Entry:
    return fleet.Entry(key, "task", title or f"title {key}", "m1", window="window:w", block="block:p",
                       implementing=True)


def _interrupted_view(log: chatlog.ChatLog, ids: set[str]) -> chatlog.View:
    v = log.view()
    return chatlog.View(v.messages, v.turns, frozenset(ids), v.last_seq)


class TeamFixture(unittest.TestCase):
    """Isolate store.ROOT, AGEHA_STATE_DIR, registry.load, task.resting, and store.pid_alive."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state = self.root / "agent-task"
        self.chat_dir = self.root / "ageha-state"
        self.state.mkdir()
        self.chat_dir.mkdir()
        self._old_root = store.ROOT
        store.ROOT = self.state
        self._env = mock.patch.dict(os.environ, {
            "AGEHA_STATE_DIR": str(self.chat_dir),
            "AGEHA_SETTINGS_DIR": str(self.root / "no-settings"),
            "AGEHA_MODELS_OVERLAY": str(self.root / "no-overlay.json"),
            "AGEHA_LANG": "en",
        })
        self._env.start()
        self.models: dict[str, Model] = {}
        self.resting_map: dict[str, float] = {}
        self.alive_pids: set[int] = set()
        self._patches = [
            mock.patch.object(registry, "load", side_effect=lambda: dict(self.models)),
            mock.patch.object(task, "resting", side_effect=lambda now=None: dict(self.resting_map)),
            mock.patch.object(store, "pid_alive", side_effect=lambda pid: bool(pid and pid in self.alive_pids)),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        self._env.stop()
        store.ROOT = self._old_root
        self.tmp.cleanup()

    def save_task(self, tid: str, *, status: Status = Status.RUNNING, team_map: dict | None = None,
                  pid: int | None = None, stop_reason: str | None = None, resumed_from: str | None = None,
                  created: float = 100.0, updated: float | None = None) -> Task:
        t = Task(id=tid, repo="/repo", base="main", base_sha="deadbeef", mode="local", title=f"Task {tid}",
                 status=status, team=dict(team_map or {}), pid=pid, stop_reason=stop_reason,
                 resumed_from=resumed_from, created=created)
        t.save()
        if updated is not None:
            raw = json.loads((t.dir / "task.json").read_text())
            raw["updated"] = updated
            (t.dir / "task.json").write_text(json.dumps(raw))
            t = store.load(tid)
        return t


class TeamRowsTest(TeamFixture):
    def test_g1_and_g2_running_tasks_with_and_without_who_and_active_step(self):
        self.alive_pids.update({101, 102, 103, 104})
        # G1: active step with who
        self.save_task("t1", pid=101, team_map={"implementer": "m1", "reviewer": "m2"}, created=100.0)
        events.append("t1", "step", kind="implement", round=1, who=["m1"])
        ts1 = events.for_task("t1")[0].ts
        # No active step -> all unique models in t.team wait with first role key
        self.save_task("t4", pid=104, team_map={"implementer": "m4", "reviewer": "m5", "contract": "m5"}, created=123.0)
        # G2: empty who picks role from step kind
        self.save_task("t2", pid=102, team_map={"implementer": "m6", "reviewer": "m7"}, created=100.0)
        events.append("t2", "step", kind="review", round=1, who=[])
        ts2 = events.for_task("t2")[0].ts
        # Unmapped step kind with empty who gives no WORKING row
        self.save_task("t3", pid=103, team_map={"implementer": "m8", "reviewer": "m9"}, created=100.0)
        events.append("t3", "step", kind="verify", round=1, who=[])
        ts3 = events.for_task("t3")[0].ts

        got = team.rows(now=500.0)
        self.assertEqual([r for r in got if r.task == "t1"], [
            team.Row("m1", "implementer", team.WORKING, "t1", "implement 1", ts1),
            team.Row("m2", "reviewer", team.WAITING, "t1", "implement 1", ts1),
        ])
        self.assertEqual([r for r in got if r.task == "t2"], [
            team.Row("m7", "reviewer", team.WORKING, "t2", "review 1", ts2),
            team.Row("m6", "implementer", team.WAITING, "t2", "review 1", ts2),
        ])
        self.assertEqual([r for r in got if r.task == "t3"], [
            team.Row("m8", "implementer", team.WAITING, "t3", "verify 1", ts3),
            team.Row("m9", "reviewer", team.WAITING, "t3", "verify 1", ts3),
        ])
        self.assertEqual([r for r in got if r.task == "t4"], [
            team.Row("m4", "implementer", team.WAITING, "t4", "", 123.0),
            team.Row("m5", "reviewer", team.WAITING, "t4", "", 123.0),
        ])

    def test_g3_g4_g5_stop_owners_and_ignored_terminal_tasks(self):
        self.save_task("t-arch", status=Status.ESCALATED, stop_reason="consult",
                       team_map={"implementer": "m1", "architect": "arch1"}, updated=200.0)
        self.save_task("t-no-arch", status=Status.ESCALATED, stop_reason="consult",
                       team_map={"implementer": "m1"}, updated=205.0)
        self.save_task("t-human", status=Status.NEEDS_HUMAN, updated=210.0)
        self.save_task("t-rebase", status=Status.NEEDS_HUMAN, stop_reason="rebase_conflict", updated=220.0)
        self.save_task("t-stale", status=Status.RUNNING, pid=999, updated=230.0)
        # G5: resumed, merged, discarded give no row
        self.save_task("t-old", status=Status.ESCALATED, stop_reason="timeout", updated=150.0)
        self.save_task("t-new", status=Status.MERGED, resumed_from="t-old", updated=240.0)
        self.save_task("t-disc", status=Status.DISCARDED, updated=250.0)

        owes = [r for r in team.rows(now=500.0) if r.state == team.OWES]
        self.assertEqual(owes, [
            team.Row("arch1", "architect", team.OWES, "t-arch", "consult", 200.0),
            team.Row("chief", "architect", team.OWES, "t-no-arch", "consult", 205.0),
            team.Row("chief", "chief", team.OWES, "t-rebase", "rebase_conflict", 220.0),
            team.Row("chief", "chief", team.OWES, "t-stale", "stale", 230.0),
            team.Row("person", "person", team.OWES, "t-human", "needs_human", 210.0),
        ])

    def test_g6_g7_resting_idle_and_order(self):
        self.models = {"m-work": _model("m-work"), "m-idle": _model("m-idle"), "m-rest": _model("m-rest")}
        self.alive_pids.add(101)
        self.save_task("t1", pid=101, team_map={"implementer": "m-work", "reviewer": "m-wait"})
        events.append("t1", "step", kind="implement", round=1, who=["m-work"])
        self.save_task("t-stale", status=Status.RUNNING, pid=999, updated=230.0)
        until = datetime(2026, 12, 11, 22, 30, 0, tzinfo=timezone.utc).timestamp()
        self.resting_map.update({"m-work": until, "m-rest": until})

        got = team.rows(now=1000.0)
        self.assertEqual([(r.state, r.agent) for r in got], [
            (team.OWES, "chief"),
            (team.WORKING, "m-work"),
            (team.WAITING, "m-wait"),
            (team.RESTING, "m-rest"),
            (team.RESTING, "m-work"),
            (team.IDLE, "m-idle"),
            (team.IDLE, "person"),
        ])
        rest_work = next(r for r in got if r.agent == "m-work" and r.state == team.RESTING)
        self.assertEqual(rest_work, team.Row("m-work", "", team.RESTING, "", "until 2026-12-11T22:30:00Z", 1000.0))
        self.assertEqual([r.state for r in got if r.agent == "chief"], [team.OWES])
        self.assertEqual([r.state for r in got if r.agent == "person"], [team.IDLE])

    def test_g8_corrupt_task_json_and_broken_events_skip_only_that_task(self):
        self.alive_pids.update({101, 102})
        bad_dir = self.state / "tasks" / "t0-corrupt"
        bad_dir.mkdir(parents=True)
        (bad_dir / "task.json").write_text("{not json")
        self.save_task("t1-good", pid=101, team_map={"implementer": "m1"})
        events.append("t1-good", "step", kind="implement", round=1, who=["m1"])
        self.save_task("t2-bad-events", pid=102, team_map={"implementer": "m2"})

        got = team.rows(now=500.0)
        self.assertTrue(any(r.agent == "m1" and r.state == team.WORKING and r.task == "t1-good" for r in got))

        real_for_task = events.for_task
        with mock.patch.object(events, "for_task",
                               side_effect=lambda tid: (_ for _ in ()).throw(RuntimeError("bad"))
                               if tid == "t2-bad-events" else real_for_task(tid)):
            got2 = team.rows(now=500.0)
        self.assertTrue(any(r.agent == "m1" and r.state == team.WORKING and r.task == "t1-good" for r in got2))
        self.assertFalse(any(r.task == "t2-bad-events" for r in got2))

    def test_g12_recast_during_step_and_edge_cases(self):
        self.models = {"m1": _model("m1"), "m2": _model("m2"), "m3": _model("m3")}
        self.alive_pids.update({101, 102})
        self.save_task("t1", pid=101, team_map={"implementer": "m2", "reviewer": "m3"})
        events.append("t1", "step", kind="implement", round=1, who=["m1"])
        events.append("t1", "model_unavailable", role="implementer", model="m1",
                      kind="rate_limited", replaced=True, cast={"implementer": "m2"})

        got = team.rows(now=500.0)
        self.assertEqual([(r.agent, r.role, r.state) for r in got if r.task == "t1"], [
            ("m2", "implementer", team.WORKING), ("m3", "reviewer", team.WAITING),
        ])
        self.assertEqual([r for r in got if r.agent == "m1"], [team.Row("m1", "", team.IDLE, "", "", 0.0)])

        self.resting_map["m1"] = datetime(2026, 12, 11, 22, 0, 0, tzinfo=timezone.utc).timestamp()
        self.assertEqual([r.state for r in team.rows(now=500.0) if r.agent == "m1"], [team.RESTING])

        # Edge cases: pre-step event ignored, replaced=False ignored, fallback to t.team, no duplicate in who, removal
        self.save_task("t2", pid=102, team_map={"implementer": "m2", "architect": None})
        events.append("t2", "model_unavailable", role="implementer", model="m1", replaced=True,
                      cast={"implementer": "m9"})
        events.append("t2", "step", kind="review", round=1, who=["m1", "m2", "m-arch"])
        events.append("t2", "model_unavailable", role="implementer", model="m1", replaced=False)
        events.append("t2", "model_unavailable", role="implementer", model="m1", replaced=True)
        events.append("t2", "model_unavailable", role="architect", model="m-arch", replaced=True,
                      cast={"architect": None})
        self.assertEqual([(r.agent, r.state) for r in team.rows(now=500.0) if r.task == "t2"], [("m2", team.WORKING)])

    def test_g13_and_g14_none_in_team_and_empty_team_with_who(self):
        self.alive_pids.update({101, 102})
        self.save_task("t-consult", status=Status.ESCALATED, stop_reason="consult",
                       team_map={"implementer": "m1", "contract": "m2", "reviewer": "m3", "architect": None},
                       updated=200.0)
        self.save_task("t-run", pid=101,
                       team_map={"implementer": "m1", "contract": "m2", "reviewer": "m3", "architect": None})
        events.append("t-run", "step", kind="implement", round=1, who=["m1"])
        self.save_task("t-empty", pid=102, team_map={})
        events.append("t-empty", "step", kind="implement", round=1, who=["m4"])
        ts_empty = events.for_task("t-empty")[0].ts
        self.save_task("t-human", status=Status.NEEDS_HUMAN, updated=210.0)

        got = team.rows(now=500.0)
        self.assertTrue(all(isinstance(r.agent, str) and r.agent for r in got))
        self.assertEqual([r for r in got if r.task == "t-consult"],
                         [team.Row("chief", "architect", team.OWES, "t-consult", "consult", 200.0)])
        self.assertEqual({r.agent for r in got if r.task == "t-run"}, {"m1", "m2", "m3"})
        self.assertEqual([r for r in got if r.task == "t-empty"],
                         [team.Row("m4", "", team.WORKING, "t-empty", "implement 1", ts_empty)])

    def test_g29_none_in_team_running_task_rows_exactly(self):
        self.alive_pids.add(101)
        self.save_task("t-run", pid=101,
                       team_map={"implementer": "m1", "contract": "m2", "reviewer": "m3", "architect": None})
        events.append("t-run", "step", kind="implement", round=1, who=["m1"])
        ts = events.for_task("t-run")[0].ts
        self.assertEqual([r for r in team.rows(now=500.0) if r.task == "t-run"], [
            team.Row("m1", "implementer", team.WORKING, "t-run", "implement 1", ts),
            team.Row("m2", "contract", team.WAITING, "t-run", "implement 1", ts),
            team.Row("m3", "reviewer", team.WAITING, "t-run", "implement 1", ts),
        ])

    def test_g12_recast_before_snapshot(self):
        self.alive_pids.add(101)
        self.save_task("t1", pid=101, team_map={"implementer": "m1", "reviewer": "m3"})
        events.append("t1", "step", kind="implement", round=1, who=["m1"])
        ts = events.for_task("t1")[0].ts
        self.assertEqual([r for r in team.rows(now=500.0) if r.task == "t1"], [
            team.Row("m1", "implementer", team.WORKING, "t1", "implement 1", ts),
            team.Row("m3", "reviewer", team.WAITING, "t1", "implement 1", ts),
        ])

    def test_g32_mixed_recast_state_uses_default_rules(self):
        self.alive_pids.add(101)
        t = self.save_task("t1", pid=101, team_map={"implementer": "m2", "reviewer": "m3"}, updated=300.0)
        events.append("t1", "step", kind="implement", round=1, who=["m1"])
        ts = events.for_task("t1")[0].ts
        self.assertEqual([r for r in team.rows(now=500.0) if r.task == "t1"], [
            team.Row("m1", "", team.WORKING, "t1", "implement 1", ts),
            team.Row("m2", "implementer", team.WAITING, "t1", "implement 1", ts),
            team.Row("m3", "reviewer", team.WAITING, "t1", "implement 1", ts),
        ])

        self.alive_pids.clear()
        got = team.rows(now=500.0)
        self.assertEqual([r for r in got if r.task == "t1"],
                         [team.Row("chief", "chief", team.OWES, "t1", "stale", t.updated)])
        self.assertEqual([r.state for r in got if r.agent == "chief"], [team.OWES])

    def test_g15_and_g19_held_and_rebase_conflict_never_owe_person(self):
        self.save_task("t-held", status=Status.NEEDS_HUMAN, stop_reason="held", updated=200.0)
        got = team.rows(now=500.0)
        self.assertFalse(any(r.task == "t-held" for r in got))
        self.assertEqual([r for r in got if r.agent == "person"],
                         [team.Row("person", "person", team.IDLE, "", "", 0.0)])

        self.save_task("t-rebase", status=Status.NEEDS_HUMAN, stop_reason="rebase_conflict", updated=210.0)
        got2 = team.rows(now=500.0)
        self.assertFalse(any(r.agent == "person" and r.state == team.OWES for r in got2))
        self.assertIn(team.Row("chief", "chief", team.OWES, "t-rebase", "rebase_conflict", 210.0), got2)

        self.save_task("t-real", status=Status.NEEDS_HUMAN, updated=220.0)
        self.assertEqual([r for r in team.rows(now=500.0) if r.agent == "person"],
                         [team.Row("person", "person", team.OWES, "t-real", "needs_human", 220.0)])

    def test_g16_g20_g21_g23_chief_chat_states(self):
        db_path = self.chat_dir / "chat.db"
        self.assertFalse(db_path.exists())
        got = team.rows(now=500.0)
        self.assertFalse(db_path.exists())
        self.assertEqual([r for r in got if r.agent == "chief"], [team.Row("chief", "chief", team.IDLE)])
        self.assertFalse(any(r.agent in ("chat", "chat-interrupted") for r in got))

        # Stale task without chat.db (G23)
        self.save_task("t-stale", status=Status.RUNNING, pid=999, updated=230.0)
        got_no_db = team.rows(now=500.0)
        self.assertFalse(any(r.agent in ("chat", "chat-interrupted") for r in got_no_db))
        (self.state / "tasks" / "t-stale" / "task.json").unlink()

        # Non-chief bot turn is ignored; live chief turns use earliest started (G16)
        log = chatlog.ChatLog("main")
        m0 = log.add_message("you", "scout msg")
        log.claim_turn("scout", m0)
        self.assertEqual([r for r in team.rows(now=500.0) if r.agent == "chief"],
                         [team.Row("chief", "chief", team.IDLE)])

        m1 = log.add_message("you", "hi")
        t1 = log.claim_turn("chief", m1)
        m1b = log.add_message("you", "second")
        t1b = log.claim_turn("chief", m1b)
        assert t1 is not None and t1b is not None
        started1 = log.view().turns[t1]["started"]
        got_live = team.rows(now=500.0)
        self.assertEqual([r for r in got_live if r.agent == "chief"],
                         [team.Row("chief", "chief", team.WORKING, "", "chat", started1)])
        self.assertFalse(any(r.agent == "chat" for r in got_live))
        log.end_turn(t1b, chatlog.CANCELLED)

        # Live chief turn while chief owes a stale task (G16, G20)
        self.save_task("t-stale", status=Status.RUNNING, pid=999, updated=230.0)
        got_owes_live = team.rows(now=500.0)
        self.assertEqual([r for r in got_owes_live if r.agent == "chief"],
                         [team.Row("chief", "chief", team.OWES, "t-stale", "stale", 230.0)])
        self.assertEqual([r for r in got_owes_live if r.agent == "chat"],
                         [team.Row("chat", "chief", team.WORKING, "", "chief turn", started1)])
        self.assertFalse(any(r.agent == "chat-interrupted" for r in got_owes_live))

        # Interrupted chief turn while chief owes (G23)
        # The most recent chief turn is t1b (claimed after t1), so both are marked interrupted here.
        latest = max(log.view().turns[t]["started"] for t in (t1, t1b))
        with mock.patch.object(chatlog.ChatLog, "view", return_value=_interrupted_view(log, {t1, t1b})):
            got_owes_int = team.rows(now=500.0)
        self.assertEqual([r for r in got_owes_int if r.agent == "chief"],
                         [team.Row("chief", "chief", team.OWES, "t-stale", "stale", 230.0)])
        self.assertFalse(any(r.agent == "chat" for r in got_owes_int))
        self.assertEqual([r for r in got_owes_int if r.agent == "chat-interrupted"],
                         [team.Row("chat-interrupted", "chief", team.IDLE, "", "chat interrupted", latest)])

        # Ended turn while chief owes -> no chat or chat-interrupted row (G20, G23)
        log.end_turn(t1, chatlog.DONE, text="hello")
        self.assertFalse(any(r.agent in ("chat", "chat-interrupted") for r in team.rows(now=500.0)))

        # Interrupted turn with nothing owed (G21), then later ended turn recovers to plain IDLE
        (self.state / "tasks" / "t-stale" / "task.json").unlink()
        m2 = log.add_message("you", "again")
        t2 = log.claim_turn("chief", m2)
        assert t2 is not None
        started2 = log.view().turns[t2]["started"]
        with mock.patch.object(chatlog.ChatLog, "view", return_value=_interrupted_view(log, {t2})):
            got_int = team.rows(now=500.0)
        self.assertEqual([r for r in got_int if r.agent == "chief"],
                         [team.Row("chief", "chief", team.IDLE, "", "chat interrupted", started2)])
        self.assertFalse(any(r.agent in ("chat", "chat-interrupted") for r in got_int))

        m3 = log.add_message("you", "third")
        t3 = log.claim_turn("chief", m3)
        assert t3 is not None
        log.end_turn(t3, chatlog.DONE, text="done")
        with mock.patch.object(chatlog.ChatLog, "view", return_value=_interrupted_view(log, {t2})):
            self.assertEqual([r for r in team.rows(now=500.0) if r.agent == "chief"],
                             [team.Row("chief", "chief", team.IDLE)])

        with mock.patch.object(chatlog.ChatLog, "view", side_effect=chatlog.ChatLogError("locked")):
            self.assertEqual([r for r in team.rows(now=500.0) if r.agent == "chief"],
                             [team.Row("chief", "chief", team.IDLE)])

    def test_team_module_does_not_import_tui_or_rich(self):
        source = (HERE.parent / "ageha" / "team.py").read_text()
        self.assertNotIn("tui", source)
        self.assertNotIn("rich", source)


class TeamCliAndChatTest(TeamFixture):
    def test_g9_cli_team_text_and_json(self):
        self.models = {"m1": _model("m1")}
        self.save_task("t-human", status=Status.NEEDS_HUMAN, updated=210.0)

        out_text = io.StringIO()
        with redirect_stdout(out_text):
            rc = cli.main(["team"])
        self.assertEqual(rc, 0)
        expected_rows = team.rows()
        self.assertEqual(out_text.getvalue().splitlines(), team.lines(expected_rows))
        self.assertEqual(len(out_text.getvalue().splitlines()), 1 + len(expected_rows))

        out_json = io.StringIO()
        with redirect_stdout(out_json):
            rc_j = cli.main(["team", "--json"])
        self.assertEqual(rc_j, 0)
        parsed = json.loads(out_json.getvalue())
        self.assertEqual(len(parsed), len(expected_rows))
        for obj in parsed:
            self.assertEqual(set(obj.keys()), {"agent", "role", "state", "task", "why", "since"})
            self.assertIn(obj["state"], {team.WORKING, team.WAITING, team.OWES, team.RESTING, team.IDLE})

        out_help = io.StringIO()
        with redirect_stdout(out_help):
            cli.main(["--help"])
        self.assertIn("ageha team", out_help.getvalue())

    def test_g17_chat_slash_team_command_and_help(self):
        help_lines = chat.HELP_TEXT.splitlines()
        tasks_idx = next(i for i, line in enumerate(help_lines) if "/tasks" in line)
        self.assertIn("/team", help_lines[tasks_idx + 1])
        self.assertIn("/team", chat.__doc__ or "")

        log = chatlog.ChatLog("main")
        sample = [
            team.Row("chief", "chief", team.OWES, "t1", "stale", 10.0),
            team.Row("m1", "implementer", team.WORKING, "t2", "implement 1", 20.0),
        ]
        stream = io.StringIO()
        with mock.patch.object(team, "rows", return_value=sample):
            chat._handle_command("/team", [], log=log, start_dir=self.root, input_fn=lambda _: "", stream=stream)
        self.assertEqual(stream.getvalue().splitlines(), team.lines(sample))
        self.assertEqual(log.view().messages, ())

        stream2 = io.StringIO()
        chat._handle_command("/team", ["x"], log=log, start_dir=self.root, input_fn=lambda _: "", stream=stream2)
        self.assertEqual(stream2.getvalue().strip(), "Usage: /team")

        stream3 = io.StringIO()
        with mock.patch.object(team, "rows", side_effect=RuntimeError("boom")):
            chat._handle_command("/team", [], log=log, start_dir=self.root, input_fn=lambda _: "", stream=stream3)
        self.assertIn("Could not read the team: boom", stream3.getvalue())


class WatchScreenTeamTest(unittest.TestCase):
    def _render(self, items, tasks, state, width: int, height: int, team_rows=(), lang: str = "en") -> list[str]:
        console = Console(width=width, height=height, record=True, file=io.StringIO())
        with mock.patch.dict(os.environ, {"AGEHA_LANG": lang}), \
                mock.patch.object(fleet, "detail", return_value=[]), \
                mock.patch.object(tui, "_steps", return_value=([], [])):
            console.print(tui.screen(items, tasks, state, console, now=10.0, team=team_rows))
        return console.export_text().splitlines()

    def _detail_height(self, lines: list[str], title: str) -> int:
        top = next(i for i, line in enumerate(lines) if title in line and "╭" in line)
        bot = next(i for i, line in enumerate(lines) if "╰" in line and "╯" in line)
        return bot - top + 1

    def test_g11_empty_team_matches_screen_without_team(self):
        e = _entry("t1")
        c1 = Console(width=120, height=24, record=True, file=io.StringIO())
        c2 = Console(width=120, height=24, record=True, file=io.StringIO())
        with mock.patch.object(fleet, "detail", return_value=[]), mock.patch.object(tui, "_steps", return_value=([], [])):
            l1 = tui.screen([e], [], fleet.State(), c1, now=10.0)
            l2 = tui.screen([e], [], fleet.State(), c2, now=10.0, team=())
            c1.print(l1)
            c2.print(l2)
        self.assertEqual(c1.export_text(), c2.export_text())
        self.assertEqual([child.name for child in l1.children], ["list", "footer"])

    def test_g30_empty_team_matches_screen_with_detail_open(self):
        e = _entry("t1")
        state = fleet.State(selected="t1", open=True)
        c1 = Console(width=120, height=24, record=True, file=io.StringIO())
        c2 = Console(width=120, height=24, record=True, file=io.StringIO())
        with mock.patch.object(fleet, "detail", return_value=[]), mock.patch.object(tui, "_steps", return_value=([], [])):
            l1 = tui.screen([e], [], state, c1, now=10.0)
            l2 = tui.screen([e], [], state, c2, now=10.0, team=())
            c1.print(l1)
            c2.print(l2)
        self.assertEqual(c1.export_text(), c2.export_text())
        self.assertEqual([child.name for child in l1.children], ["list", "detail", "footer"])
        self.assertEqual([child.name for child in l2.children], ["list", "detail", "footer"])

    def test_g18_screen_shows_team_and_interactive_passes_team_rows(self):
        sample = [team.Row("m1", "implementer", team.WORKING, "t1", "implement 1", 10.0)]
        text = "\n".join(self._render([_entry("t1")], [], fleet.State(), width=120, height=24, team_rows=sample))
        self.assertIn("Team", text)
        self.assertIn("working", text)
        self.assertIn("m1", text)

        with mock.patch.object(fleet, "entries", return_value=[_entry("t1")]), \
                mock.patch.object(tui, "_tasks", return_value=[]), \
                mock.patch.object(team, "rows", return_value=sample):
            self.assertEqual(tui._refresh()[2], sample)
        with mock.patch.object(fleet, "entries", return_value=[]), \
                mock.patch.object(tui, "_tasks", return_value=[]), \
                mock.patch.object(team, "rows", side_effect=RuntimeError("db error")):
            self.assertEqual(tui._refresh()[2], [])

        seen_team = []

        class _FakeLive:
            def __init__(self, *a, **k):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def update(self, *a, **k):
                pass

        with mock.patch.object(sys.stdin, "fileno", return_value=0), \
                mock.patch.object(tui.termios, "tcgetattr", return_value=[]), \
                mock.patch.object(tui.termios, "tcsetattr"), \
                mock.patch.object(tui.tty, "setcbreak"), \
                mock.patch.object(tui, "Live", _FakeLive), \
                mock.patch.object(tui, "_refresh", return_value=([], [], sample)), \
                mock.patch.object(tui, "screen", side_effect=lambda *a, team=(), **k: seen_team.append(team)), \
                mock.patch.object(tui.select, "select", return_value=([0], [], [])), \
                mock.patch.object(tui.os, "read", return_value=b"q"):
            self.assertEqual(tui.interactive(), 0)
        self.assertEqual(seen_team, [sample])

    def test_g22_g24_g25_g26_g27_g28_team_section_layout_and_pointers(self):
        long_items = [_entry(f"t{i}") for i in range(15)]
        twenty = [team.Row(f"agent-{i:02d}", "implementer", team.WORKING, f"t{i}", "implement 1", 10.0)
                  for i in range(20)]
        one = [team.Row("m1", "implementer", team.WORKING, "t1", "implement 1", 10.0)]
        wide_row = [team.Row("m1", "implementer", team.WORKING, "t1", "WIDE_WHY_" + "x" * 61, 10.0)]
        detail_entry = _entry("t1", title="Detail Title")
        detail_state = fleet.State(selected="t1", open=True)

        # G22: 20 rows cut at height 24; 3 short rows fit in full without right-cut pointer
        lines20 = self._render(long_items, [], fleet.State(), width=120, height=24, team_rows=twenty)
        self.assertEqual(len(lines20), 24)
        text20 = "\n".join(lines20)
        self.assertIn("Team", text20)
        self.assertIn("State", text20)
        for i in range(7):
            self.assertIn(f"agent-{i:02d}", text20)
        self.assertNotIn("agent-07", text20)
        self.assertTrue(any("13 more: ageha team or /team in the chat" in line for line in lines20))

        lines3 = self._render(long_items, [], fleet.State(), width=120, height=24, team_rows=twenty[:3])
        self.assertEqual(len(lines3), 24)
        text3 = "\n".join(lines3)
        for i in range(3):
            self.assertIn(f"agent-{i:02d}", text3)
        self.assertNotIn("more:", text3)
        self.assertNotIn("Rows cut at the right", text3)

        # G24: height 10 with detail open -> 6-line detail, footer, compact team; height 24 -> 13-line detail, full team
        lines10 = self._render([detail_entry], [], detail_state, width=120, height=10, team_rows=one)
        self.assertEqual(len(lines10), 10)
        self.assertEqual(self._detail_height(lines10, "Detail Title"), 6)
        self.assertTrue(any("q quit" in line for line in lines10))
        self.assertTrue(any("Team: 1 rows: ageha team or /team in the chat" in line for line in lines10))

        lines24d = self._render([detail_entry], [], detail_state, width=120, height=24, team_rows=one)
        self.assertEqual(len(lines24d), 24)
        self.assertEqual(self._detail_height(lines24d, "Detail Title"), 13)
        self.assertIn("m1", "\n".join(lines24d))
        self.assertNotIn("Team: 1 rows", "\n".join(lines24d))

        # G25 & G26 & G27: width 60 pointers in English and identical under AGEHA_LANG=ja
        en_compact = self._render([detail_entry], [], detail_state, width=60, height=10, team_rows=one, lang="en")
        ja_compact = self._render([detail_entry], [], detail_state, width=60, height=10, team_rows=one, lang="ja")
        self.assertEqual(len(en_compact), 10)
        self.assertEqual(ja_compact, en_compact)
        self.assertTrue(any("Team: 1 rows: ageha team or /team in the chat" in line for line in en_compact))

        en_cut = self._render(long_items, [], fleet.State(), width=60, height=24, team_rows=twenty, lang="en")
        ja_cut = self._render(long_items, [], fleet.State(), width=60, height=24, team_rows=twenty, lang="ja")
        self.assertEqual(len(en_cut), 24)
        self.assertEqual(ja_cut, en_cut)
        self.assertTrue(any("13 more: ageha team or /team in the chat" in line for line in en_cut))

        en_wide = self._render(long_items, [], fleet.State(), width=60, height=24, team_rows=wide_row, lang="en")
        ja_wide = self._render(long_items, [], fleet.State(), width=60, height=24, team_rows=wide_row, lang="ja")
        self.assertEqual(len(en_wide), 24)
        self.assertEqual(ja_wide, en_wide)
        self.assertIn("Team", "\n".join(en_wide))
        self.assertIn("State", "\n".join(en_wide))
        self.assertTrue(any("working" in line and "m1" in line for line in en_wide))
        self.assertTrue(any("Rows cut at the right: ageha team or /team in the chat" in line for line in en_wide))

        # G28: wide row switches full -> cut when detail open at 60x24; short row stays full
        g28_wide = self._render([detail_entry], [], detail_state, width=60, height=24, team_rows=wide_row)
        self.assertEqual(len(g28_wide), 24)
        self.assertEqual(self._detail_height(g28_wide, "Detail Title"), 13)
        self.assertTrue(any("q quit" in line for line in g28_wide))
        text_g28w = "\n".join(g28_wide)
        self.assertIn("Team", text_g28w)
        self.assertIn("State", text_g28w)
        self.assertTrue(any("1 more: ageha team or /team in the chat" in line for line in g28_wide))
        self.assertNotIn("Rows cut at the right", text_g28w)
        self.assertNotIn("WIDE_WHY_", text_g28w)

        short_row = [team.Row("m1", "implementer", team.WORKING, "t1", "step", 10.0)]
        g28_short = self._render([detail_entry], [], detail_state, width=60, height=24, team_rows=short_row)
        self.assertEqual(len(g28_short), 24)
        text_g28s = "\n".join(g28_short)
        self.assertIn("Team", text_g28s)
        self.assertIn("State", text_g28s)
        self.assertTrue(any("working" in line and "m1" in line for line in g28_short))
        self.assertNotIn("more:", text_g28s)
        self.assertNotIn("Rows cut at the right", text_g28s)


if __name__ == "__main__":
    unittest.main()
