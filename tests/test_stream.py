"""Runtime calls stream their reduced, masked stdout events to `<log>.stream` (chat/S7, agentkit/runtimes.py)."""

import dataclasses
import io
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from agentkit import events, modelfacts as mf, runtimes, store  # noqa: E402
from agentkit.registry import Model  # noqa: E402
from agentkit.store import Task  # noqa: E402
from ageha import board, chat, fleet, tui  # noqa: E402
from rich.console import Console  # noqa: E402

SECRET = "dummy-secret-0123456789"

# What the CLIs print (samples of 2026-12-11), with extra fields the reduction must drop at every level.
CLAUDE_LINES = [
    json.dumps({"type": "system", "subtype": "init", "cwd": "/w", "tools": ["Read"], "session_id": "s1",
                "env": {"HOME": "/h"}}),
    json.dumps({"type": "assistant", "session_id": "s1", "message": {"id": "m1", "usage": {"input_tokens": 1}, "content": [
        {"type": "tool_use", "id": "tu1", "name": "Read", "input": {"file_path": "/w/a.txt", "limit": 5, "cwd": "/w"}}]}}),
    json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "content": "contents of a"}]}}),
    json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "hello", "citations": []}]}}),
    json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "hello", "session_id": "s1",
                "usage": {"input_tokens": 11, "output_tokens": 22}, "total_cost_usd": 0.01}),
]
CODEX_LINES = [
    json.dumps({"type": "thread.started", "thread_id": "t1"}),
    json.dumps({"type": "item.completed", "item": {"id": "i0", "type": "agent_message", "text": "I'll read a.txt."}}),
    json.dumps({"type": "item.started", "item": {"id": "i1", "type": "command_execution",
                                                  "command": "/bin/bash -lc 'cat a.txt'", "aggregated_output": "",
                                                  "exit_code": None, "status": "in_progress"}}),
    json.dumps({"type": "item.completed", "item": {"id": "i1", "type": "command_execution",
                                                    "command": "/bin/bash -lc 'cat a.txt'",
                                                    "aggregated_output": "contents of a", "exit_code": 0,
                                                    "status": "completed"}}),
    json.dumps({"type": "item.completed", "item": {"id": "i2", "type": "file_change", "status": "completed",
                                                    "changes": [{"path": "/w/a.txt", "kind": "update"}]}}),
    "not json at all",
    json.dumps({"type": "turn.completed", "usage": {"input_tokens": 33, "output_tokens": 44}}),
]
AGY_LINES = [
    json.dumps({"event": "init", "cwd": "/w", "env": {"X": "y"}}),
    json.dumps({"event": "step_update", "step_update": {
        "step_index": 2, "state": "ACTIVE", "step_type": "tool", "tool_name": "read_file", "status": "x",
        "tool_info": {"name": "read_file", "parameters": {"Path": "/w/a.txt", "Limit": 3}}}}),
    json.dumps({"event": "step_update", "step_update": {"step_index": 3, "state": "ACTIVE",
                                                         "step_type": "agent_response", "text_delta": "hello"}}),
    json.dumps({"event": "result", "result": {"conversation_id": "c1", "status": "SUCCESS", "response": "hello\n",
                                              "usage": {"input_tokens": 55, "output_tokens": 66}}}),
]
SAMPLES = {"claude-code": CLAUDE_LINES, "codex-cli": CODEX_LINES, "agy-cli": AGY_LINES}
NAMES = {"claude-code": "mc", "codex-cli": "mx", "agy-cli": "ma"}
TEXTS = {"claude-code": "hello", "codex-cli": "codex answer", "agy-cli": "hello\n"}

ALLOWED_KEYS = {"type", "subtype", "is_error", "event", "message", "content", "name", "input", "file_path", "command",
                "pattern", "description", "thinking", "text", "item", "exit_code", "changes", "path",
                "step_update", "step_index", "state", "step_type", "tool_name", "text_delta", "tool_info",
                "parameters", "Path", "CommandLine", "Command", "Query", "Pattern"}
STREAM_LINE = re.compile(r"^\d+\.\d{3}\t\d+\t\{.*\}\n$")


def fake_cli(path: Path, lines: list[str], *, out: str | None = "codex answer", code: int = 0,
             stderr: str = "") -> Path:
    """A CLI that prints `lines` (`@wait FILE` waits for FILE, bounded; `@sleep S` sleeps) and, given `-o F`
    (codex), writes `out` to F first."""
    path.write_text(
        f"#!{sys.executable}\nimport sys, time\nfrom pathlib import Path\n"
        f"LINES = {lines!r}\nOUT = {out!r}\nargs = sys.argv[1:]\n"
        "if OUT is not None and '-o' in args:\n    Path(args[args.index('-o') + 1]).write_text(OUT)\n"
        f"sys.stderr.write({stderr!r})\nsys.stderr.flush()\n"
        "for line in LINES:\n"
        "    if line.startswith('@wait '):\n"
        "        f, end = Path(line[6:]), time.time() + 30\n"
        "        while not f.exists() and time.time() < end:\n            time.sleep(0.01)\n"
        "    elif line.startswith('@sleep '):\n        time.sleep(float(line[7:]))\n"
        "    else:\n        print(line, flush=True)\n"
        f"sys.exit({code})\n")
    path.chmod(0o755)
    return path


def model(name: str, runtime: str, cmd: Path) -> Model:
    return Model(name=name, runtime=runtime, family="f", command_name=str(cmd))


def agy_deltas(*deltas: str, step: int = 4) -> list[str]:
    return ([json.dumps({"event": "step_update", "step_update": {
        "step_index": step, "state": "ACTIVE", "step_type": "agent_response", "text_delta": d}}) for d in deltas]
        + [AGY_LINES[-1]])


def stored(stream: Path) -> list[dict]:
    """The JSON part of every data line of a stream file."""
    return [json.loads(line.split("\t", 2)[2]) for line in stream.read_text().splitlines()[1:]]


def keys(v) -> set:
    if isinstance(v, dict):
        return set(v) | set().union(*(keys(x) for x in v.values()))
    if isinstance(v, list):
        return set().union(*(keys(x) for x in v)) if v else set()
    return set()


def deltas_of(stream: Path, step: int = 4) -> list[str]:
    return [d["step_update"]["text_delta"] for d in stored(stream)
            if d.get("step_update", {}).get("step_index") == step and "text_delta" in d["step_update"]]


def render(renderable) -> str:
    c = Console(width=200, record=True, file=io.StringIO())
    c.print(renderable)
    return c.export_text()


class StateFixture(unittest.TestCase):
    """A temp state dir (tasks, events, facts, chat log) and helpers for running tasks and their views."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        (self.base / "facts").mkdir()
        for p in (mock.patch.object(store, "ROOT", self.base / "state"),
                  mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": str(self.base / "facts"),
                                               "AGEHA_STATE_DIR": str(self.base / "chat")}),
                  mock.patch.object(runtimes, "_RECORD_WARNED", False)):
            p.start()
            self.addCleanup(p.stop)
        self.n = 0

    def running_task(self, tid: str = "t1", title: str = "Add div", step: str = "review") -> Task:
        t = Task(id=tid, repo="/r", base="main", base_sha="0" * 40, mode="local", title=title, pid=os.getpid(),
                 created=time.time() - 1)
        t.save()
        (t.dir / "logs").mkdir(parents=True, exist_ok=True)
        events.append(t.id, "step", kind=step, round=1)
        return t

    def req(self, name: str = "call", log: Path | None = None, **kw) -> runtimes.Request:
        kw.setdefault("timeout_s", 30)
        return runtimes.Request("Do it.", self.base, log or self.base / f"{name}.log", **kw)

    def cli(self, lines, **kw) -> Path:
        self.n += 1
        return fake_cli(self.base / f"cli-{self.n}", lines, **kw)

    def feed(self, t: Task) -> str:
        return render(tui.feed_view(t))

    def detail(self, t: Task) -> str:
        e = fleet.task_entry(t)
        return "\n".join(x.plain for x in tui.detail_lines(e, 200, 100, Console(width=200, file=io.StringIO())))

    def rows(self, t: Task) -> str:
        return "\n".join(x.plain for x in tui._entry_rows(fleet.task_entry(t), False, time.time()))

    def side(self, t: Task) -> str:
        return render(tui.side([t]))

    def doing(self) -> str:
        out = io.StringIO()
        script = iter(["/doing", "/quit"])
        self.assertEqual(chat.run(input_fn=lambda _p="": next(script), out=out), 0)
        return out.getvalue()


class StreamFileTest(StateFixture):
    def test_each_runtime_streams_every_stdout_line_reduced_in_order_and_returns_the_same_reply(self):
        for runtime, lines in SAMPLES.items():
            with self.subTest(runtime=runtime):
                m = model(NAMES[runtime], runtime, self.cli(lines))
                req = self.req(runtime)
                reply = runtimes.call(m, req)
                self.assertEqual(reply.text, TEXTS[runtime])
                text = req.log.read_text()
                self.assertTrue(text.startswith("$ "))
                self.assertIn("\n--- prompt\n", text)
                self.assertIn("\n--- stdout\n" + "".join(x + "\n" for x in lines) + "\n--- stderr\n", text)
                raw = req.log.with_suffix(".stream").read_text()
                self.assertTrue(raw.startswith(f"#who\t{m.name}\n"))
                data = raw.splitlines(keepends=True)[1:]
                self.assertEqual(len(data), len(lines))
                for line in data:
                    self.assertRegex(line, STREAM_LINE)
                seqs = [int(line.split("\t")[1]) for line in data]
                self.assertEqual(seqs, sorted(set(seqs)))
                reducer = runtimes._StreamReducer(())
                self.assertEqual(stored(req.log.with_suffix(".stream")),
                                 [json.loads(reducer.line(x)) for x in lines])
                [obs] = mf.load(mf.scope(m))
                self.assertTrue(obs.ok)
        claude = runtimes.call(model("mc", "claude-code", self.cli(CLAUDE_LINES)), self.req("c2"))
        self.assertEqual((claude.session_id, claude.structured, claude.usage["usage"]),
                         ("s1", None, {"input_tokens": 11, "output_tokens": 22}))
        agy = runtimes.call(model("ma", "agy-cli", self.cli(AGY_LINES)), self.req("a2"))
        self.assertEqual(agy.session_id, "c1")

    def test_schema_results(self):
        review = {"verdict": "approve", "findings": []}
        schema = {"type": "object"}
        claude = self.cli([json.dumps({"type": "system"}), json.dumps(
            {"type": "result", "is_error": False, "result": "", "structured_output": review, "session_id": "s"})])
        agy = self.cli([json.dumps({"event": "init"}), json.dumps({"event": "result", "result": {
            "conversation_id": "c", "status": "SUCCESS", "response": "{}", "structured_output": review}})])
        codex = self.cli([json.dumps({"type": "turn.completed"})], out=json.dumps(review))
        for runtime, cmd in (("claude-code", claude), ("agy-cli", agy), ("codex-cli", codex)):
            with self.subTest(runtime=runtime):
                reply = runtimes.call(model("m", runtime, cmd), self.req(runtime, schema=schema))
                self.assertEqual(reply.structured, review)

    def test_error_results_keep_their_kinds(self):
        cases = [
            ("claude-code", [CLAUDE_LINES[0], json.dumps({"type": "result", "is_error": True, "result": "boom"})], 0,
             "agent_error"),
            ("claude-code", [CLAUDE_LINES[0], CLAUDE_LINES[1]], 1, "agent_error"),
            ("agy-cli", [AGY_LINES[0], json.dumps({"event": "result", "result": {
                "conversation_id": "c", "status": "ERROR", "error": "boom"}})], 0, "unavailable"),
            ("agy-cli", [AGY_LINES[0], json.dumps({"event": "result", "result": {
                "conversation_id": "c", "status": "ERROR", "error": "You've hit your usage limit."}})], 0,
             "rate_limited"),
            ("codex-cli", [CODEX_LINES[0], json.dumps({"type": "turn.failed", "error": {"message": "boom"}})], 1,
             "unavailable"),
        ]
        for i, (runtime, lines, code, kind) in enumerate(cases):
            with self.subTest(case=i):
                req = self.req(f"e{i}")
                with self.assertRaises(runtimes.AgentError) as ctx:
                    runtimes.call(model(f"m{i}", runtime, self.cli(lines, code=code, out=None)), req)
                self.assertEqual(ctx.exception.kind, kind)
                self.assertEqual(len(stored(req.log.with_suffix(".stream"))), len(lines))

    def test_timeout_and_missing_command(self):
        for runtime in SAMPLES:
            with self.subTest(runtime=runtime):
                req = self.req(f"to-{runtime}", timeout_s=1)
                cmd = self.cli([SAMPLES[runtime][1], "@sleep 30"])
                with self.assertRaises(runtimes.AgentError) as ctx:
                    runtimes.call(model("slow", runtime, cmd), req)
                self.assertEqual(ctx.exception.kind, "timeout")
                self.assertEqual(len(stored(req.log.with_suffix(".stream"))), 1)
                with self.assertRaises(runtimes.AgentError) as ctx:
                    runtimes.call(model("gone", runtime, self.base / "does-not-exist"), self.req(f"gone-{runtime}"))
                self.assertEqual(ctx.exception.kind, "unavailable")

    def test_the_timeout_bounds_a_call_whose_output_a_left_behind_process_holds_open(self):
        for runtime in SAMPLES:
            with self.subTest(runtime=runtime):
                body = (f"#!{sys.executable}\nimport subprocess, sys\nprint({SAMPLES[runtime][1]!r}, flush=True)\n"
                        f"subprocess.Popen([{sys.executable!r}, '-c', 'import time; time.sleep(15)'])\n")
                cmd = self.base / f"leaver-{runtime}"
                cmd.write_text(body)
                cmd.chmod(0o755)
                req = self.req(f"leave-{runtime}", timeout_s=1)
                t0 = time.monotonic()
                with self.assertRaises(runtimes.AgentError) as ctx:
                    runtimes.call(model(f"lv-{runtime}", runtime, cmd), req)
                self.assertEqual(ctx.exception.kind, "timeout")
                self.assertLess(time.monotonic() - t0, 10)
                [obs] = mf.load(mf.scope(model(f"lv-{runtime}", runtime, cmd)))
                self.assertFalse(obs.ok)

    def test_carriage_returns_become_newlines_as_in_text_mode(self):
        cmd = self.base / "cr"
        cmd.write_text(f"#!{sys.executable}\nimport sys\nsys.stdout.buffer.write(b'a\\rb\\r\\n'"
                       f" + {CLAUDE_LINES[-1].encode()!r} + b'\\r\\n')\nsys.stderr.write('e\\r\\nf\\rg')\n")
        cmd.chmod(0o755)
        req = self.req("cr")
        self.assertEqual(runtimes.call(model("mc", "claude-code", cmd), req).text, "hello")
        log = req.log.read_bytes().decode()
        self.assertIn(f"--- stdout\na\nb\n{CLAUDE_LINES[-1]}\n\n--- stderr\ne\nf\ng", log)
        self.assertNotIn("\r", log)
        self.assertEqual(len(stored(req.log.with_suffix(".stream"))), 2)

    def test_a_line_is_in_the_stream_file_before_the_process_exits(self):
        release = self.base / "release"
        req = self.req("live")
        cmd = self.cli([CLAUDE_LINES[1], f"@wait {release}", CLAUDE_LINES[-1]])
        result = {}
        th = threading.Thread(target=lambda: result.update(r=runtimes.call(model("mc", "claude-code", cmd), req)))
        th.start()
        stream, end = req.log.with_suffix(".stream"), time.time() + 20
        while time.time() < end and not (stream.is_file() and len(stream.read_text().splitlines()) >= 2):
            time.sleep(0.01)
        self.assertTrue(th.is_alive())
        self.assertEqual(stored(stream)[0]["message"]["content"][0]["name"], "Read")
        release.write_text("")
        th.join(30)
        self.assertEqual(result["r"].text, "hello")


class StreamFailureTest(StateFixture):
    def _same_as_without_stream(self, runtime: str, failing, n_before: int = 0):
        """Call once normally and once under `failing` (a context); both give the same Reply, log and fact."""
        m = model(NAMES[runtime], runtime, self.cli(SAMPLES[runtime]))
        good = runtimes.call(m, self.req(f"ok-{runtime}"))
        req = self.req(f"bad-{runtime}")
        with failing(req):
            bad = runtimes.call(m, req)
        self.assertEqual(dataclasses.replace(bad, log=""), dataclasses.replace(good, log=""))
        self.assertIn("\n--- stdout\n" + "".join(x + "\n" for x in SAMPLES[runtime]) + "\n--- stderr\n",
                      req.log.read_text())
        obs = mf.load(mf.scope(m))
        self.assertEqual(len(obs), n_before + 2)
        self.assertEqual(dataclasses.replace(obs[-1], at=0, elapsed_s=0), dataclasses.replace(obs[-2], at=0, elapsed_s=0))
        return req

    def test_a_stream_path_that_cannot_be_opened_changes_nothing(self):
        for runtime in SAMPLES:
            with self.subTest(runtime=runtime):
                def failing(req):
                    req.log.with_suffix(".stream").mkdir()
                    return ExitStack()
                req = self._same_as_without_stream(runtime, failing)
                self.assertTrue(req.log.with_suffix(".stream").is_dir())

    def test_a_write_that_raises_after_the_who_line_stops_the_stream(self):
        for runtime in SAMPLES:
            with self.subTest(runtime=runtime):
                real, calls = runtimes._stream_write, []

                def flaky(f, data):
                    calls.append(data)
                    if len(calls) >= 2:
                        raise OSError("disk full")
                    real(f, data)

                req = self._same_as_without_stream(
                    runtime, lambda req: mock.patch.object(runtimes, "_stream_write", flaky))
                self.assertEqual(len(calls), 2)
                self.assertEqual(req.log.with_suffix(".stream").read_text(), f"#who\t{NAMES[runtime]}\n")

    def test_a_partial_write_leaves_one_fragment_that_no_view_shows(self):
        real = runtimes._stream_write

        class Short:
            def __init__(self, f):
                self.f = f

            def write(self, data):
                return self.f.write(data[:6])

        def raising(f, data):
            f.write(data[:6])
            raise OSError("disk full")

        for variant in ("raises", "short"):
            for runtime in SAMPLES:
                with self.subTest(variant=variant, runtime=runtime):
                    t = self.running_task(f"p-{variant}-{runtime}")
                    calls = []

                    def flaky(f, data):
                        calls.append(data)
                        if len(calls) == 2:
                            return raising(f, data) if variant == "raises" else real(Short(f), data)
                        return real(f, data)

                    m = model(NAMES[runtime], runtime, self.cli([SAMPLES[runtime][1], *SAMPLES[runtime][2:]]))
                    good = runtimes.call(m, self.req(f"g-{variant}-{runtime}"))
                    req = self.req(log=t.dir / "logs" / "impl.log")
                    with mock.patch.object(runtimes, "_stream_write", flaky):
                        bad = runtimes.call(m, req)
                    self.assertEqual(dataclasses.replace(bad, log=""), dataclasses.replace(good, log=""))
                    self.assertTrue(req.log.read_text().startswith("$ "))
                    self.assertEqual(len(calls), 2)
                    stream = req.log.with_suffix(".stream")
                    self.assertEqual(stream.read_bytes(), f"#who\t{m.name}\n".encode() + calls[1][:6])
                    self.assertEqual(board.stream_actions(stream, ""), [])
                    feed = self.feed(t)
                    self.assertIn("No activity yet", feed)
                    self.assertNotIn(calls[1][:6].decode(), feed)
                    self.assertIn(f"{t.id}  {t.title}\n  No activity yet.\n", self.doing())
                    again = model("next", runtime, m.command())
                    runtimes.call(again, req)  # a retry on the same log path appends after the fragment
                    acts = board.stream_actions(stream, "")
                    self.assertEqual({a.who for a in acts}, {"next"})
                    self.assertTrue(acts)
                    self.assertNotIn(calls[1][:6].decode(), self.feed(t))
                    t.status = store.Status.DISCARDED
                    t.save()


class ReductionTest(StateFixture):
    def test_secrets_tool_outputs_and_results_never_reach_the_stream(self):
        claude = [CLAUDE_LINES[0],
                  json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "content": SECRET}]}}),
                  f"warning {SECRET}",
                  json.dumps({"type": "result", "is_error": False, "result": f"key {SECRET}", "session_id": "s",
                              "usage": {"input_tokens": 1}})]
        codex = [json.dumps({"type": "item.started", "item": {"type": "command_execution",
                                                               "command": f"echo {SECRET}", "aggregated_output": ""}}),
                 json.dumps({"type": "item.completed", "item": {"type": "command_execution", "command": f"echo {SECRET}",
                                                                 "aggregated_output": f"{SECRET}\n", "exit_code": 0}}),
                 f"warning {SECRET}", json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1}})]
        agy = [json.dumps({"event": "step_update", "step_update": {
            "step_index": 2, "state": "ACTIVE", "step_type": "tool", "tool_name": "run_command",
            "tool_info": {"parameters": {"CommandLine": f"echo {SECRET}"}}}}),
            f"warning {SECRET}",
            json.dumps({"event": "result", "result": {"conversation_id": "c", "status": "SUCCESS",
                                                      "response": f"key {SECRET}", "usage": {"input_tokens": 1}}})]
        with mock.patch.dict(os.environ, {"AGEHA_TEST_API_KEY": SECRET}):
            replies = {}
            for runtime, lines in (("claude-code", claude), ("codex-cli", codex), ("agy-cli", agy)):
                req = self.req(f"s-{runtime}")
                replies[runtime] = runtimes.call(model(NAMES[runtime], runtime, self.cli(lines)), req)
                raw = req.log.with_suffix(".stream").read_text()
                self.assertNotIn(SECRET, raw)
                for word in ("aggregated_output", "usage", '"result":', '"response"', "tool_result", "warning", "key "):
                    self.assertNotIn(word, raw)
                acts = [a.text for a in board.stream_actions(req.log.with_suffix(".stream"), "")]
                if runtime == "codex-cli":
                    self.assertIn("$ echo ***", acts)
                if runtime == "agy-cli":
                    self.assertEqual(acts, ["run_command echo ***"])
        self.assertEqual(replies["claude-code"].text, f"key {SECRET}")
        self.assertEqual(replies["agy-cli"].text, f"key {SECRET}")
        self.assertEqual(replies["codex-cli"].text, "codex answer")

    def test_only_allowlisted_keys_are_stored(self):
        extra = {"cwd": "/w", "tools": ["x"], "env": {"A": "b"}, "aggregated_output": "o", "kind": "k", "status": "s"}

        def spice(v):
            if isinstance(v, dict):
                return {**extra, **{k: spice(x) for k, x in v.items()}}
            if isinstance(v, list):
                return [spice(x) for x in v]
            return v

        thinking = json.dumps({"type": "assistant", "message": {"content": [
            {"type": "thinking", "thinking": "hmm", "signature": "sig"},
            {"type": "tool_use", "name": "Bash", "input": {"command": "ls", "description": "list", "timeout": 5}},
            {"type": "image", "source": {"data": "xx"}}]}})
        for runtime, lines in SAMPLES.items():
            with self.subTest(runtime=runtime):
                spiced = [json.dumps(spice(json.loads(x))) if x.startswith("{") else x
                          for x in lines + ([thinking] if runtime == "claude-code" else [])]
                req = self.req(f"k-{runtime}")
                runtimes.call(model(NAMES[runtime], runtime, self.cli(spiced)), req)
                rows = stored(req.log.with_suffix(".stream"))
                self.assertEqual(len(rows), len(spiced))
                for row in rows:
                    self.assertLessEqual(keys(row), ALLOWED_KEYS, row)

    def _agy(self, name, deltas, env):
        """An agy call made for a running task (its stream is in the task's logs)."""
        t = self.running_task(name)
        req = self.req(log=t.dir / "logs" / "agy.log")
        with mock.patch.dict(os.environ, env):
            reply = runtimes.call(model("ma", "agy-cli", self.cli(agy_deltas(*deltas))), req)
        return req.log.with_suffix(".stream"), reply

    def _views_hold(self, stream: Path, *, show: str, hide: tuple[str, ...]):
        t = store.load(stream.parent.parent.name)
        for view in (self.feed(t), self.detail(t), self.doing()):
            self.assertIn(show, view)
            for h in hide:
                self.assertNotIn(h, view)
        t.status = store.Status.DISCARDED
        t.save()

    def test_a_secret_split_across_deltas_is_masked_as_a_whole(self):
        env = {"AGEHA_TEST_API_KEY": SECRET}
        stream, reply = self._agy("split", ["Key: ", "dummy-secret-", "0123456789", " done"], env)
        raw = stream.read_text()
        for piece in (SECRET, "dummy-secret-", "dummy-secret"):
            self.assertNotIn(piece, raw)
        self.assertEqual("".join(deltas_of(stream)), "Key: *** done")
        self.assertEqual([a.text for a in board.stream_actions(stream, "")], ["💬 Key: *** done"])
        self.assertEqual(reply.text, "hello\n")
        self._views_hold(stream, show="Key: *** done", hide=("dummy", "y-", "t-", "-0"))

        stream, _ = self._agy("tail", ["Key: ", "dummy"], env)
        self.assertNotIn("dummy", "".join(deltas_of(stream)))

    def test_a_secret_split_without_surrounding_text(self):
        stream, reply = self._agy("bare", ["dummy-secret-", "0123456789"], {"AGEHA_TEST_API_KEY": SECRET})
        self.assertEqual(deltas_of(stream), ["", "***"])
        raw = stream.read_text()
        for piece in (SECRET, "dummy-secret-", "0123456789"):
            self.assertNotIn(piece, raw)
        self.assertEqual([a.text for a in board.stream_actions(stream, "")], ["💬 ***"])
        self.assertEqual(reply.text, "hello\n")
        self._views_hold(stream, show="***", hide=(SECRET, "dummy-secret-", "0123456789"))

    def test_masking_never_forms_a_secret(self):
        secrets = ("dummy-key-1234", "********")
        self.assertEqual(runtimes.mask("dummy-key-1234" * 3, secrets), "***")
        self.assertNotIn("********", runtimes.mask("*****dummy-key-1234", secrets))
        env = {"TEST_TOKEN": "dummy-key-1234", "TEST_PASSWORD": "********"}
        stream, _ = self._agy("form", ["dummy-key-", "1234dummy-key-1234dummy-key-1234", " done"], env)
        self.assertEqual(deltas_of(stream), ["", "", "*** done"])
        for s in secrets:
            self.assertNotIn(s, stream.read_text())
            self.assertNotIn(s, "".join(deltas_of(stream)))
        self.assertEqual([a.text for a in board.stream_actions(stream, "")], ["💬 *** done"])
        self._views_hold(stream, show="*** done", hide=secrets)

        stream, _ = self._agy("form2", ["dummy-key-", "1234dummy-key-1234dummy-key-1234"], env)
        self.assertEqual([d for d in deltas_of(stream) if d], [])


class StreamActionsTest(unittest.TestCase):
    def _file(self, tmp: str, lines: list[str], garbage: bool = True) -> Path:
        r = runtimes._StreamReducer(())
        f = Path(tmp) / "x.stream"
        body = "#who\tm\n" + "".join(f"{100 + i}.000\t{i + 1}\t{r.line(x)}\n" for i, x in enumerate(lines))
        if garbage:
            body += "garbage\n1.0\tx\t{}\n1.0\t2\tnot json\n"
        f.write_text(body)
        return f

    def test_the_samples_become_actions(self):
        expected = {"claude-code": ["Read a.txt", "💬 hello"],
                    "codex-cli": ["💬 I'll read a.txt.", "$ /bin/bash -lc 'cat a.txt'", "edit a.txt"],
                    "agy-cli": ["read_file a.txt", "💬 hello"]}
        with tempfile.TemporaryDirectory() as tmp:
            for runtime, lines in SAMPLES.items():
                with self.subTest(runtime=runtime):
                    acts = board.stream_actions(self._file(tmp, lines), "/w")
                    self.assertEqual([a.text for a in acts], expected[runtime])
                    self.assertTrue(all(a.who == "m" and a.seq > 0 for a in acts))

    def test_a_missing_file_a_missing_who_line_and_a_fragment(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(board.stream_actions(Path(tmp) / "none.stream", ""), [])
            f = Path(tmp) / "y.stream"
            f.write_text("1.0\t1\t{}\n")
            self.assertEqual(board.stream_actions(f, ""), [])
            f.write_text("#who\tm\n1.0\t1\t" + json.dumps({"type": "assistant", "message": {"content": [
                {"type": "text", "text": "hi"}]}}))  # no final newline: a fragment
            self.assertEqual(board.stream_actions(f, ""), [])


if __name__ == "__main__":
    unittest.main()
