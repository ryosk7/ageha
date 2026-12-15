"""The implementer in a Rex pane (agentkit/panes.py) and the interactive dashboard's data and keys (ageha/fleet.py)."""

import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from ageha import board, fleet, tui  # noqa: E402
from agentkit import panes, runtimes  # noqa: E402
from agentkit.registry import Model  # noqa: E402
from rich.console import Console  # noqa: E402


def iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts)) + ".000Z"


class TrustTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Path(self.tmp.name) / "cfg"
        self.cfg.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_folder_is_trusted_when_it_or_a_folder_above_it_was_accepted(self):
        (self.cfg / ".claude.json").write_text(json.dumps(
            {"projects": {"/home/u/dev": {"hasTrustDialogAccepted": True}, "/other": {}}}))
        self.assertTrue(panes.trusted(self.cfg, Path("/home/u/dev/repo/task")))
        self.assertTrue(panes.trusted(self.cfg, Path("/home/u/dev")))
        self.assertFalse(panes.trusted(self.cfg, Path("/home/u")))
        self.assertFalse(panes.trusted(self.cfg, Path("/other/x")))

    def test_no_state_file_trusts_nothing(self):
        self.assertFalse(panes.trusted(self.cfg, Path("/a")))

    def test_trust_adds_only_what_is_missing_and_keeps_the_rest_of_the_file(self):
        (self.cfg / ".claude.json").write_text(json.dumps({"numStartups": 3, "projects": {
            "/a": {"hasTrustDialogAccepted": True, "allowedTools": ["x"]}}}))
        self.assertEqual(panes.trust(self.cfg, [Path("/a/b"), Path("/c")]), [Path("/c")])
        data = json.loads((self.cfg / ".claude.json").read_text())
        self.assertEqual(data["numStartups"], 3)
        self.assertEqual(data["projects"]["/a"], {"hasTrustDialogAccepted": True, "allowedTools": ["x"]})
        self.assertTrue(data["projects"]["/c"]["hasTrustDialogAccepted"])
        self.assertEqual(panes.trust(self.cfg, [Path("/c")]), [])

    def test_the_default_config_dir_keeps_its_state_in_the_home_folder(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": ""}):
            self.assertEqual(panes.state_file(Path.home() / ".claude"), Path.home() / ".claude.json")
        self.assertEqual(panes.state_file(self.cfg), self.cfg / ".claude.json")

    def test_a_worktree_of_an_untrusted_repository_is_not_usable(self):
        repo, wt = Path(self.tmp.name) / "elsewhere" / "repo", Path(self.tmp.name) / "trusted" / "wt"
        repo.mkdir(parents=True)
        for args in (["init", "-q"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty",
                                      "-m", "x"], ["worktree", "add", "-q", str(wt)]):
            subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
        (self.cfg / ".claude.json").write_text(json.dumps({"projects": {str(wt.parent.resolve()): {
            "hasTrustDialogAccepted": True}}}))
        self.assertEqual(panes.repository(wt), repo.resolve())
        self.assertIn(str(repo.resolve()), panes.unusable(self.cfg, wt, "do it"))
        data = json.loads((self.cfg / ".claude.json").read_text())
        data["projects"][str(repo.parent.parent.resolve())] = {"hasTrustDialogAccepted": True}  # a folder above it
        (self.cfg / ".claude.json").write_text(json.dumps(data))
        self.assertIn("repository", panes.unusable(self.cfg, wt, "do it"))  # Claude Code still asks for the repo
        data = json.loads((self.cfg / ".claude.json").read_text())
        data["projects"][str(repo.resolve())] = {"hasTrustDialogAccepted": True}
        (self.cfg / ".claude.json").write_text(json.dumps(data))
        self.assertIsNone(panes.unusable(self.cfg, wt, "do it"))

    def test_why_a_pane_cannot_be_used(self):
        (self.cfg / ".claude.json").write_text(json.dumps({"projects": {"/w": {"hasTrustDialogAccepted": True}}}))
        self.assertIsNone(panes.unusable(self.cfg, Path("/w/t"), "do it"))
        self.assertIn("does not trust", panes.unusable(self.cfg, Path("/x"), "do it"))
        self.assertIn("too long", panes.unusable(self.cfg, Path("/w/t"), "x" * (panes.ARGV_LIMIT + 1)))
        self.assertIsNotNone(panes.unusable(None, Path("/w/t"), "do it"))


class UsageTest(unittest.TestCase):
    def test_each_message_counts_once_and_only_from_this_round(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "s.jsonl"
            u1 = {"input_tokens": 100, "output_tokens": 10}
            u2 = {"input_tokens": 7, "output_tokens": 3, "cache_read_input_tokens": 50}
            rows = [{"timestamp": iso(1000), "message": {"role": "assistant", "id": "m0", "usage": u1}},
                    {"timestamp": iso(2000), "message": {"role": "assistant", "id": "m1", "usage": u2}},
                    {"timestamp": iso(2001), "message": {"role": "assistant", "id": "m1", "usage": u2}},
                    {"timestamp": iso(2002), "message": {"role": "user", "content": "hi"}}, "not json"]
            f.write_text("\n".join(r if isinstance(r, str) else json.dumps(r) for r in rows))
            got = panes.usage(f, since=1500)
            self.assertEqual(got["usage"]["input_tokens"], 7)
            self.assertEqual(got["usage"]["output_tokens"], 3)
            self.assertEqual(got["usage"]["cache_read_input_tokens"], 50)
            self.assertEqual(got["num_turns"], 1)
            self.assertEqual(panes.usage(f)["usage"]["input_tokens"], 107)
            self.assertEqual(panes.usage(Path(tmp) / "missing")["num_turns"], 0)


# A stand-in for interactive Claude Code: does its "turn" (as the Stop hook would, writes the stop record), then
# stays open like a session waiting for the next message, until it is ended.
FAKE_SESSION = """import json, os, sys, time
mode, done = sys.argv[1], sys.argv[2]
if mode == "finish":
    open(done + ".tmp", "w").write(json.dumps({"session_id": "s1", "transcript_path": "/none",
                                               "last_assistant_message": "DONE " + os.environ.get("SEEN", ""),
                                               "rex": os.environ.get("REX_BLOCK", "")}))
    os.replace(done + ".tmp", done)
elif mode == "exit":
    sys.exit(0)
time.sleep(60)
"""


class FakeHost:
    """Runs the pane's command as a local process instead of in Rex."""

    def __init__(self, closed_after: float | None = None):
        self.procs, self.spawned, self.closed_after, self.start = [], [], closed_after, time.monotonic()

    def open(self, argv, cwd):
        spec = Path(argv[-1])
        self.spawned.append((json.loads(spec.read_text()), stat.S_IMODE(spec.stat().st_mode)))
        self.procs.append(subprocess.Popen(argv, cwd=cwd, env={**os.environ, "REX_BLOCK": "block:pane"}))
        return "block:p1"

    def alive(self, block):
        for p in self.procs:  # Rex reaps what runs in its panes; here this process must
            p.poll()
        return self.closed_after is None or time.monotonic() - self.start < self.closed_after

    def host(self):
        return panes.Host(open=self.open, alive=self.alive)


class RunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        (self.dir / "fake.py").write_text(FAKE_SESSION)
        self.done = self.dir / "implement-1.stop.json"
        self.poll = mock.patch.object(panes, "POLL_S", 0.05)
        self.poll.start()

    def tearDown(self):
        self.poll.stop()
        self.tmp.cleanup()

    def wait(self, fake):
        for p in fake.procs:
            p.wait(timeout=10)

    def cmd(self, mode):
        return [sys.executable, str(self.dir / "fake.py"), mode, str(self.done)]

    def test_returns_the_stop_record_ends_the_session_and_removes_the_launch_file(self):
        fake = FakeHost()
        record = panes.run(self.cmd("finish"), {**os.environ, "SEEN": "env", "REX_BLOCK": "block:pipeline"}, self.dir,
                           self.done, fake.host(), 20)
        self.assertEqual(record["rex"], "block:pane")  # the session knows its own pane, not the pipeline's
        self.assertEqual(record["session_id"], "s1")
        self.assertEqual(record["last_assistant_message"], "DONE env")  # the environment reached the session
        spec, mode = fake.spawned[0]
        self.assertEqual(mode, 0o600)  # the environment may carry credentials
        self.assertEqual(spec["cwd"], str(self.dir))
        self.assertFalse(list(self.dir.glob("*.spawn.json")))
        self.assertIsNotNone(fake.procs[0].wait(timeout=10))  # ended, not left waiting for a next message

    def test_a_session_that_exits_without_finishing_is_an_error(self):
        fake = FakeHost()
        with self.assertRaisesRegex(RuntimeError, "exited"):
            panes.run(self.cmd("exit"), dict(os.environ), self.dir, self.done, fake.host(), 20)
        self.wait(fake)

    def test_a_session_that_never_starts_is_an_error_not_a_long_wait(self):
        fake = FakeHost()
        real = panes.tunables.value
        with mock.patch.object(panes.tunables, "value", lambda n: 0.2 if n == "pane_session_grace_s" else real(n)):
            with self.assertRaisesRegex(RuntimeError, "dialog"):
                panes.run(self.cmd("wait"), dict(os.environ), self.dir, self.done, fake.host(), 20,
                          started=lambda: False)
        self.wait(fake)

    def test_a_closed_pane_is_an_error(self):
        fake = FakeHost(closed_after=0.0)
        with self.assertRaisesRegex(RuntimeError, "closed"):
            panes.run(self.cmd("wait"), dict(os.environ), self.dir, self.done, fake.host(), 20)
        self.assertIsNotNone(fake.procs[0].wait(timeout=10))

    def test_a_session_that_does_not_finish_in_time_times_out_and_is_ended(self):
        fake = FakeHost()
        with self.assertRaises(TimeoutError):
            panes.run(self.cmd("wait"), dict(os.environ), self.dir, self.done, fake.host(), 1)
        self.assertIsNotNone(fake.procs[0].wait(timeout=10))

    def test_no_pane_is_an_error(self):
        host = panes.Host(open=lambda argv, cwd: None, alive=lambda b: True)
        with self.assertRaisesRegex(RuntimeError, "could not open"):
            panes.run(self.cmd("finish"), {}, self.dir, self.done, host, 5)
        self.assertFalse(list(self.dir.glob("*.spawn.json")))


class RuntimeTest(unittest.TestCase):
    """The claude-code runtime runs the implementer in a pane when it can, headless otherwise."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.cfg = self.base / "cfg"
        self.cfg.mkdir()
        (self.cfg / ".claude.json").write_text(json.dumps(
            {"projects": {str(self.base / "wt"): {"hasTrustDialogAccepted": True}}}))
        self.model = Model(name="m", runtime="claude-code", family="f", command_name="claude",
                           config_dir_value=str(self.cfg))
        self.seen = {}
        self._facts_env = mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": str(self.base / "facts")})
        self._facts_env.start()

    def tearDown(self):
        self._facts_env.stop()
        self.tmp.cleanup()

    def req(self, cwd, prompt="---\ntitle: x\n---\nDo it."):
        host = panes.Host(open=lambda argv, c: "block:p", alive=lambda b: True)
        return runtimes.Request(prompt, cwd, self.base / "logs" / "implement-1.txt", access="edit", system="sys",
                                pane=host)

    def fake_run(self, cmd, env, cwd, done, host, timeout_s, started=None):
        self.seen.update(cmd=cmd, done=done)
        return {"session_id": "s9", "transcript_path": str(self.base / "none"), "last_assistant_message": "report"}

    def test_interactive_with_the_headless_permissions_refusing_instead_of_asking(self):
        with mock.patch.object(panes, "run", self.fake_run):
            reply = runtimes.claude_code(self.model, self.req(self.base / "wt" / "task"))
        cmd = self.seen["cmd"]
        self.assertNotIn("-p", cmd)
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "dontAsk")
        self.assertEqual(cmd[-2:], ["--", "---\ntitle: x\n---\nDo it."])  # a spec starting with --- is not an option
        settings = json.loads(cmd[cmd.index("--settings") + 1])
        self.assertTrue(settings["sandbox"]["enabled"])
        self.assertIn(str(self.seen["done"]), settings["hooks"]["Stop"][0]["hooks"][0]["command"])
        self.assertEqual(cmd[cmd.index("--allowedTools") + 1], ",".join(runtimes.EDIT_ALLOWED))
        self.assertEqual(cmd[cmd.index("--disallowedTools") + 1], ",".join(runtimes.EDIT_DENIED))
        self.assertIs(settings["sandbox"]["autoAllowBashIfSandboxed"], True)
        self.assertEqual((reply.session_id, reply.text), ("s9", "report"))
        self.assertIn("interactive", reply.log and Path(reply.log).read_text())

    def test_an_untrusted_worktree_runs_headless(self):
        calls = []

        def fake_exec(cmd, req, env, argv_prompt=None, who="", done=None):
            calls.append(cmd)
            stdout = "\n".join(json.dumps(e) for e in (
                {"type": "system", "subtype": "init", "session_id": "h"},
                {"type": "result", "is_error": False, "session_id": "h", "result": "ok"})) + "\n"
            return subprocess.CompletedProcess(cmd, 0, stdout, "")

        with mock.patch.object(panes, "run", self.fake_run), mock.patch.object(runtimes, "_exec", fake_exec):
            reply = runtimes.claude_code(self.model, self.req(self.base / "elsewhere"))
        self.assertEqual(reply.session_id, "h")
        self.assertIn("-p", calls[0])
        self.assertEqual(calls[0][calls[0].index("--permission-mode") + 1], "acceptEdits")
        self.assertNotIn("cmd", self.seen)

    def test_a_pane_failure_is_an_agent_error_of_the_right_kind(self):
        def timeout(*a, **k):
            raise TimeoutError("slow")

        with mock.patch.object(panes, "run", timeout):
            with self.assertRaises(runtimes.AgentError) as e:
                runtimes.claude_code(self.model, self.req(self.base / "wt" / "task"))
        self.assertEqual(e.exception.kind, "timeout")


def entry(key="t1", kind="task", block="block:p", implementing=True, window="window:w"):
    return fleet.Entry(key, kind, f"title {key}", "qwen", window=window if kind == "task" else None,
                       block=block if kind == "task" else None, implementing=implementing)


class SubagentListTest(unittest.TestCase):
    def test_lists_subagents_at_work_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            d = cfg / "projects" / "-home-u" / "sess" / "subagents"
            d.mkdir(parents=True)
            for name, meta, age in (("agent-a", {"description": "Survey", "agentType": "general-purpose"}, 5),
                                    ("agent-b", {"description": "Done", "finished": True}, 5),
                                    ("agent-c", {"description": "Dead"}, fleet.SUBAGENT_IDLE_S + 60)):
                (d / f"{name}.meta.json").write_text(json.dumps(meta))
                (d / f"{name}.jsonl").write_text("")
                os.utime(d / f"{name}.jsonl", (time.time() - age, time.time() - age))
            got = fleet.subagents([cfg])
        self.assertEqual([(e.title, e.who, e.kind) for e in got], [("Survey", "general-purpose", "subagent")])
        self.assertIsNone(got[0].window)


class SessionListTest(unittest.TestCase):
    def test_lists_live_interactive_sessions_in_rex_panes_but_not_task_implementers(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            (cfg / "sessions").mkdir()
            me = os.getpid()
            rows = {"1.json": {"pid": me, "kind": "interactive", "sessionId": "s1", "cwd": "/home/u/dev",
                               "name": "dev-1", "status": "busy"},
                    "2.json": {"pid": me, "kind": "sdk-cli", "sessionId": "s2", "cwd": "/x"},     # headless
                    "3.json": {"pid": 2 ** 22 + 7, "kind": "interactive", "sessionId": "s3", "cwd": "/y"},  # gone
                    "4.json": {"pid": me, "kind": "interactive", "sessionId": "s4", "cwd": "/w/task"},
                    "5.json": "not json"}
            for name, row in rows.items():
                (cfg / "sessions" / name).write_text(row if isinstance(row, str) else json.dumps(row))
            blocks = iter(["block:a", "block:impl"])
            with mock.patch.object(fleet, "_rex_block", side_effect=lambda pid: next(blocks)):
                got = fleet.sessions([("claude", cfg)], {"block:impl"}, {"block:a": "window:1"})
        self.assertEqual([(e.kind, e.title, e.who, e.state, e.block, e.window) for e in got],
                         [("session", "dev-1", "claude", "busy", "block:a", "window:1")])
        self.assertEqual(got[0].transcripts[0], cfg / "projects" / "-home-u-dev" / "s1.jsonl")

    def test_a_process_outside_rex_has_no_pane(self):
        with mock.patch.object(Path, "read_bytes", return_value=b"HOME=/h\0PATH=/b\0"):
            self.assertIsNone(fleet._rex_block(1))
        with mock.patch.object(Path, "read_bytes", return_value=b"HOME=/h\0REX_BLOCK=block:z\0"):
            self.assertEqual(fleet._rex_block(1), "block:z")


class KeysTest(unittest.TestCase):
    def test_decode(self):
        self.assertEqual(fleet.decode("\x1b[A\x1b[Bj\r\x7f"), ["up", "down", "j", "enter", "backspace"])
        self.assertEqual(fleet.decode("直して\x1b"), ["直", "し", "て", "esc"])
        self.assertEqual(fleet.decode("\x1b[C"), ["other"])

    def test_select_open_and_jump(self):
        items = [entry("t1"), entry("s1", kind="subagent")]
        st = fleet.State()
        fleet.press(st, "down", items)
        self.assertEqual(st.selected, "s1")
        fleet.press(st, "down", items)
        self.assertEqual(st.selected, "s1")
        fleet.press(st, "enter", items)
        self.assertTrue(st.open)
        self.assertEqual(fleet.press(st, "t", items), [])
        self.assertIn("subagent", st.note)
        fleet.press(st, "up", items)
        self.assertEqual(fleet.press(st, "t", items), [fleet.Effect("focus", "window:w")])
        self.assertEqual(fleet.press(st, "p", items), [fleet.Effect("focus", "block:p")])
        self.assertEqual(fleet.press(st, "p", items, pane_alive=lambda b: False), [fleet.Effect("focus", "window:w")])
        fleet.press(st, "esc", items)
        self.assertFalse(st.open)
        self.assertEqual(fleet.press(st, "q", items), [fleet.Effect("quit")])

    def test_an_instruction_goes_to_the_working_implementer_only(self):
        items = [entry("t1")]
        st = fleet.State()
        fleet.press(st, "i", items)
        self.assertTrue(st.typing and st.open)
        for k in "テストもq":  # while typing, letters are text, not commands
            self.assertEqual(fleet.press(st, k, items), [])
        fleet.press(st, "backspace", items)
        self.assertEqual(fleet.press(st, "enter", items), [fleet.Effect("send", "block:p", "テストも")])
        self.assertFalse(st.typing)
        fleet.press(st, "i", items)
        fleet.press(st, "esc", items)
        self.assertEqual((st.typing, st.buffer), (False, ""))
        for case in ([entry("t2", implementing=False)], [entry("t3", block=None)], [entry("s", kind="subagent")]):
            st = fleet.State()
            fleet.press(st, "i", case)
            self.assertFalse(st.typing)
            self.assertTrue(st.note)
        st = fleet.State()
        fleet.press(st, "i", [entry("t4")], pane_alive=lambda b: False)
        self.assertFalse(st.typing)

    def test_a_session_takes_an_instruction_whether_busy_or_idle(self):
        s = fleet.Entry("session:1", "session", "dev-1", "claude", window="window:w", block="block:s", state="idle")
        st = fleet.State()
        fleet.press(st, "i", [s])
        self.assertTrue(st.typing)
        fleet.press(st, "x", [s])
        self.assertEqual(fleet.press(st, "enter", [s]), [fleet.Effect("send", "block:s", "x")])
        self.assertIn("dev-1", st.note)
        self.assertEqual(fleet.press(st, "p", [s]), [fleet.Effect("focus", "block:s")])
        self.assertEqual(fleet.press(st, "t", [s]), [fleet.Effect("focus", "window:w")])

    def test_nothing_listed(self):
        st = fleet.State()
        for k in ("up", "enter", "t", "p", "i"):
            self.assertEqual(fleet.press(st, k, []), [])


class ScreenTest(unittest.TestCase):
    def test_the_detail_shows_thoughts_and_words_within_the_pane(self):
        e = entry("t1")
        acts = [board.Action(1.0, "qwen", "Read a.py"),
                board.Action(2.0, "qwen", tui.say("thinking…"), "I should change x to 2 " * 10),
                board.Action(3.0, "qwen", "💬 Done", "Done.\nChanged x.")]
        console = Console(width=40, height=30, record=True, file=io.StringIO())
        with mock.patch.object(fleet, "detail", return_value=acts), mock.patch.object(tui, "_steps", return_value=([], [])):
            console.print(tui.screen([e], [], fleet.State(selected="t1", open=True), console, now=10.0))
        out = console.export_text()
        self.assertIn("Read a.py", out)
        self.assertIn("I should change x to 2", out)
        self.assertIn("Changed x.", out)
        self.assertTrue(all(len(line) <= 40 for line in out.splitlines()))

    def test_typing_shows_the_line_being_written(self):
        console = Console(width=40, height=12, record=True, file=io.StringIO())
        with mock.patch.object(fleet, "detail", return_value=[]), mock.patch.object(tui, "_steps", return_value=([], [])):
            console.print(tui.screen([entry("t1")], [], fleet.State(typing=True, buffer="テストも"), console, now=10.0))
        self.assertIn("› テストも", console.export_text())

    def test_the_empty_list_says_what_would_appear_here(self):
        hint = "Running ageha tasks, Claude Code sessions in Rex panes and subagents appear here."
        console = Console(width=120, height=20, record=True, file=io.StringIO())
        with mock.patch.object(fleet, "detail", return_value=[]), mock.patch.object(tui, "_steps", return_value=([], [])):
            console.print(tui.screen([], [], fleet.State(), console, now=10.0))
        out = console.export_text()
        self.assertIn("No agents at work", out)
        self.assertIn(hint, out)
        console = Console(width=120, height=20, record=True, file=io.StringIO())
        with mock.patch.object(fleet, "detail", return_value=[]), mock.patch.object(tui, "_steps", return_value=([], [])):
            console.print(tui.screen([entry("t1")], [], fleet.State(), console, now=10.0))
        self.assertNotIn(hint, console.export_text())


if __name__ == "__main__":
    unittest.main()
