"""Headless runtime calls stream their reduced, masked stdout events to req.log.with_suffix(".stream")."""

import errno
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from agentkit import modelfacts as mf  # noqa: E402
from agentkit import runtimes  # noqa: E402
from agentkit.registry import Model  # noqa: E402

REAL_OPEN, REAL_UNLINK, REAL_FCHMOD = os.open, os.unlink, os.fchmod
REAL_STREAM_WRITE = runtimes._stream_write


def emitter(events, stderr: str = "", code: int = 0, codex_last: str | None = None, echo: bool = False) -> str:
    """A fake CLI: prints each event (a dict as JSON, a str as is), then stderr, then exits with code."""
    body = "import json, sys\nprompt = sys.stdin.read()\n"
    if echo:  # the model repeats its prompt as an assistant text
        body += ("print(json.dumps({'type': 'assistant', 'message': {'content': "
                 "[{'type': 'text', 'text': prompt.strip()}]}}), flush=True)\n")
    body += (f"for e in {events!r}:\n    print(e if isinstance(e, str) else json.dumps(e), flush=True)\n"
             f"sys.stderr.write({stderr!r})\n")
    if codex_last is not None:
        body += f"args = sys.argv[1:]\nopen(args[args.index('-o') + 1], 'w').write({codex_last!r})\n"
    return body + f"sys.exit({code})\n"


CLAUDE_OK = [{"type": "system", "subtype": "init", "session_id": "s1", "tools": ["Read"]},
             {"type": "result", "subtype": "success", "is_error": False, "result": "ok", "session_id": "s1"}]
AGY_OK = [{"event": "init", "conversation_id": "c1"},
          {"event": "result", "result": {"conversation_id": "c1", "status": "SUCCESS", "response": "agy ok"}}]


def complete_lines(path: Path) -> list[str]:
    text = path.read_text()
    return [ln + "\n" for ln in text.split("\n")[:-1]]


def events(path: Path) -> list[dict]:
    return [json.loads(ln.split("\t", 2)[2]) for ln in complete_lines(path)[1:]]


class StreamTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.facts = self.base / "facts"
        self.facts.mkdir()
        self.fake = self.base / "fake"
        self.fake.mkdir()
        for patch in (mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": str(self.facts), "FAKE_DIR": str(self.fake)}),
                      mock.patch.object(runtimes, "_RECORD_WARNED", False)):
            patch.start()
            self.addCleanup(patch.stop)
        old = os.umask(0o022)
        self.addCleanup(os.umask, old)
        self.n = 0

    def script(self, body: str) -> Path:
        self.n += 1
        path = self.base / f"fake-cli-{self.n}"
        path.write_text(f"#!{sys.executable}\n{body}")
        path.chmod(0o755)
        return path

    def model(self, name: str, runtime: str, cmd: Path) -> Model:
        return Model(name=name, runtime=runtime, family="f", command_name=str(cmd))

    def req(self, log: str = "logs/call.txt", prompt: str = "Do it.", **kw) -> runtimes.Request:
        return runtimes.Request(prompt, self.base, self.base / log, **kw)

    def claude(self, name: str = "model-a", evts=None, **kw) -> Model:
        return self.model(name, "claude-code", self.script(emitter(CLAUDE_OK if evts is None else evts, **kw)))


class LiveStreamingTest(StreamTestBase):
    """The stream file holds an event while the CLI still runs (a build that writes at the end never finishes)."""

    def _wrapper(self, line: str) -> Path:
        path = self.base / f"wrap-{self.n}"
        self.n += 1
        path.write_text(f"#!/bin/sh\n{line} \"$@\"\n")
        path.chmod(0o755)
        return path

    def _live(self, model: Model, go: Path, expected: dict) -> runtimes.Reply:
        req = self.req("logs/live.txt")
        stream = req.log.with_suffix(".stream")
        result: dict = {}

        def run():
            try:
                result["reply"] = runtimes.call(model, req)
            except Exception as e:  # reported below
                result["error"] = e

        t = threading.Thread(target=run)
        t.start()
        try:
            deadline = time.monotonic() + 20
            seen = []
            while time.monotonic() < deadline:
                if stream.exists():
                    lines = complete_lines(stream)
                    seen = [json.loads(ln.split("\t", 2)[2]) for ln in lines[1:]]
                    if lines and lines[0] == f"#who\t{model.name}\n" and expected in seen:
                        break
                time.sleep(0.02)
            self.assertIn(expected, seen)
            self.assertEqual(stat.S_IMODE(stream.stat().st_mode), 0o600)
            self.assertTrue(t.is_alive())  # still waiting for the signal: the line was streamed live
        finally:
            go.write_text("go")
            t.join(timeout=30)
        self.assertNotIn("error", result)
        return result["reply"]

    def test_claude_code(self):
        (self.fake / "stream-wait").write_text("")
        wrapper = self._wrapper(f"FAKE_ROLE=claude exec {sys.executable} {HERE / 'fake_agent.py'}")
        reply = self._live(self.model("model-live", "claude-code", wrapper), self.fake / "stream-go",
                           {"type": "assistant", "message": {"content": [
                               {"type": "tool_use", "name": "Read", "input": {"file_path": "/w/a.txt"}}]}})
        self.assertEqual((reply.session_id, reply.text), ("implement-session", "fake implement 1"))

    def test_codex_cli(self):
        (self.fake / "codex-stream-wait").write_text("")
        wrapper = self._wrapper(f"FAKE_VENDOR=codex exec {sys.executable} {HERE / 'fake_vendor.py'}")
        reply = self._live(self.model("model-live", "codex-cli", wrapper), self.fake / "codex-stream-go",
                           {"type": "item.started", "item": {"type": "command_execution",
                                                             "command": "/bin/bash -lc 'cat a.txt'", "exit_code": None}})
        self.assertEqual(json.loads(reply.text), {"verdict": "approve", "findings": []})

    def test_agy_cli(self):
        (self.fake / "agy-stream-wait").write_text("")
        wrapper = self._wrapper(f"FAKE_VENDOR=agy exec {sys.executable} {HERE / 'fake_vendor.py'}")
        reply = self._live(self.model("model-live", "agy-cli", wrapper), self.fake / "agy-stream-go",
                           {"event": "step_update", "step_update": {
                               "step_index": 2, "state": "ACTIVE", "step_type": "tool", "tool_name": "read_file",
                               "tool_info": {"parameters": {"Path": "/w/a.txt"}}}})
        self.assertEqual((reply.session_id, json.loads(reply.text)), ("c", {"verdict": "approve", "findings": []}))


class StreamShapeTest(StreamTestBase):
    def test_one_line_per_stdout_line_in_order_with_increasing_seq(self):
        evts = [{"type": "system", "subtype": "init"}, "not json", "[1, 2]", "",
                {"type": "assistant", "message": {"content": [{"type": "text", "text": "héllo"}]}}, CLAUDE_OK[1]]
        m = self.claude("model-a", evts)
        req = self.req()
        self.assertEqual(runtimes.call(m, req).text, "ok")
        stream = req.log.with_suffix(".stream")
        text = stream.read_text(encoding="utf-8")
        self.assertTrue(text.endswith("\n"))
        lines = complete_lines(stream)
        self.assertEqual(lines[0], "#who\tmodel-a\n")
        self.assertEqual(len(lines), 1 + len(evts))
        seqs = [int(ln.split("\t")[1]) for ln in lines[1:]]
        self.assertEqual(seqs, sorted(set(seqs)))
        for ln in lines[1:]:
            self.assertRegex(ln, r"^\d+\.\d{3}\t\d+\t\{.*\}\n$")
        self.assertEqual(events(stream), [
            {"type": "system", "subtype": "init"}, {}, {}, {},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "héllo"}]}},
            {"type": "result", "subtype": "success", "is_error": False}])
        self.assertEqual(stat.S_IMODE(stream.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(req.log.stat().st_mode), 0o600)

    def test_seq_increases_across_calls_and_orders_a_frozen_clock(self):
        m = self.claude()
        r1, r2 = self.req("logs/one.txt"), self.req("logs/two.txt")
        with mock.patch.object(runtimes.time, "time", return_value=1000.0):
            runtimes.call(m, r1)
            runtimes.call(m, r2)
        s1 = [ln.split("\t") for ln in complete_lines(r1.log.with_suffix(".stream"))[1:]]
        s2 = [ln.split("\t") for ln in complete_lines(r2.log.with_suffix(".stream"))[1:]]
        self.assertEqual({ts for ts, _, _ in s1 + s2}, {"1000.000"})
        seqs = [int(seq) for _, seq, _ in s1 + s2]
        self.assertEqual(seqs, sorted(set(seqs)))

    def test_the_call_log_keeps_its_format_and_gets_the_full_stdout(self):
        m = self.claude(stderr="warn\n")
        req = self.req()
        runtimes.call(m, req)
        stdout = "".join(json.dumps(e) + "\n" for e in CLAUDE_OK)
        cmd = req.log.read_text().split("\n", 1)[0]
        self.assertIn("-p --output-format stream-json --verbose", cmd)
        self.assertEqual(req.log.read_text(), f"{cmd}\n--- prompt\nDo it.\n--- stdout\n{stdout}\n--- stderr\nwarn\n")

    def test_a_missing_command_is_unavailable_and_leaves_only_the_who_line(self):
        m = self.model("model-a", "claude-code", self.base / "does-not-exist")
        req = self.req()
        with self.assertRaises(runtimes.AgentError) as ctx:
            runtimes.call(m, req)
        self.assertEqual(ctx.exception.kind, "unavailable")
        self.assertEqual(req.log.with_suffix(".stream").read_text(), "#who\tmodel-a\n")

    def test_a_timeout_keeps_its_kind_and_the_lines_streamed_before_it(self):
        m = self.model("model-a", "claude-code", self.script(
            "import json, sys, time\nprint(json.dumps({'type': 'system', 'subtype': 'init'}), flush=True)\n"
            "time.sleep(30)\n"))
        req = self.req(timeout_s=1)
        with self.assertRaises(runtimes.AgentError) as ctx:
            runtimes.call(m, req)
        self.assertEqual(ctx.exception.kind, "timeout")
        self.assertEqual(events(req.log.with_suffix(".stream")), [{"type": "system", "subtype": "init"}])
        [obs] = mf.load(mf.scope(m))
        self.assertFalse(obs.ok)


class ReductionTest(StreamTestBase):
    def test_claude_keeps_only_the_allowlist(self):
        r = runtimes._StreamReducer(())
        line = {"type": "assistant", "session_id": "S", "message": {"id": "m", "usage": {"input_tokens": 9}, "content": [
            {"type": "tool_use", "id": "t", "name": "Bash", "input": {"command": "ls", "description": "list",
                                                                      "timeout": 5, "file_path": {"nested": "x"}}},
            {"type": "thinking", "thinking": "hmm", "signature": "sig"},
            {"type": "text", "text": "hi", "citations": ["c"]},
            {"type": "image", "source": {"data": "D"}}, "stray"]}}
        self.assertEqual(r.reduce(json.dumps(line)), {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": "ls", "description": "list"}},
            {"type": "thinking", "thinking": "hmm"}, {"type": "text", "text": "hi"}, {"type": "image"}, {}]}})
        self.assertEqual(r.reduce(json.dumps({"type": "user", "message": {"content": [
            {"type": "tool_result", "content": "SECRET OUTPUT"}]}})), {"type": "user"})
        self.assertEqual(r.reduce(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "R",
                                              "structured_output": {"a": 1}, "usage": {"x": 1}, "session_id": "S"})),
                         {"type": "result", "subtype": "success", "is_error": False})
        self.assertEqual(r.reduce(json.dumps({"type": {"deep": "obj"}})), {})

    def test_codex_and_agy_keep_only_the_allowlist(self):
        r = runtimes._StreamReducer(())
        self.assertEqual(r.reduce(json.dumps({"type": "item.completed", "item": {
            "id": "i", "type": "command_execution", "command": "cat a", "aggregated_output": "OUT", "exit_code": 0,
            "status": "completed"}})),
            {"type": "item.completed", "item": {"type": "command_execution", "command": "cat a", "exit_code": 0}})
        self.assertEqual(r.reduce(json.dumps({"type": "item.completed", "item": {
            "type": "file_change", "changes": [{"path": "/w/a.txt", "kind": "update", "diff": "D"}, 3]}})),
            {"type": "item.completed", "item": {"type": "file_change", "changes": [{"path": "/w/a.txt"}, {}]}})
        self.assertEqual(r.reduce(json.dumps({"event": "step_update", "step_update": {
            "step_index": 2, "state": "ACTIVE", "step_type": "tool", "tool_name": "run", "result": "OUT",
            "tool_info": {"name": "run", "parameters": {"CommandLine": "ls", "Cwd": "/w", "Query": "q"}}}})),
            {"event": "step_update", "step_update": {"step_index": 2, "state": "ACTIVE", "step_type": "tool",
                                                     "tool_name": "run",
                                                     "tool_info": {"parameters": {"CommandLine": "ls", "Query": "q"}}}})
        self.assertEqual(r.reduce(json.dumps({"event": "result", "result": {"response": "R", "usage": {}}})),
                         {"event": "result"})

    def test_inputs_and_dropped_fields_never_reach_the_file(self):
        prompt = "Repeat this sentence exactly."
        evts = [{"type": "user", "message": {"content": [{"type": "tool_result", "content": "TOOL-OUTPUT-1"}]}},
                {"type": "result", "is_error": False, "result": "RESULT-TEXT-2", "session_id": "SESSION-3",
                 "structured_output": {"k": "STRUCTURED-4"}, "usage": {"input_tokens": 987654}}]
        m = self.claude("model-a", evts, stderr="STDERR-TEXT-5", echo=True)
        req = self.req(prompt=prompt, schema={"type": "object"})
        reply = runtimes.call(m, req)
        self.assertEqual(reply.structured, {"k": "STRUCTURED-4"})
        text = req.log.with_suffix(".stream").read_text()
        self.assertEqual(text.count(prompt), 1)  # the model's own text, stored once; not the prompt as such
        self.assertIn({"type": "assistant", "message": {"content": [{"type": "text", "text": prompt}]}},
                      events(req.log.with_suffix(".stream")))
        for leaked in ("TOOL-OUTPUT-1", "RESULT-TEXT-2", "SESSION-3", "STRUCTURED-4", "987654", "STDERR-TEXT-5"):
            self.assertNotIn(leaked, text)


class MaskingTest(StreamTestBase):
    def test_mask_runs_until_no_secret_is_left(self):
        secrets = ("********", "dummy-key-1234")
        self.assertEqual(runtimes.mask("dummy-key-1234" * 3, secrets), "***")
        self.assertEqual(runtimes.mask("a dummy-key-1234 b", secrets), "a *** b")
        self.assertEqual(runtimes.mask("x" + "*" * 5 + "dummy-key-1234", secrets), "x***")
        self.assertEqual(runtimes.mask("ab", ()), "ab")

    def test_secrets_come_from_secret_named_env_values_of_eight_characters_or_more(self):
        env = {"MY_TOKEN": "tok-12345", "api_key": "key-12345", "AuthHeader": "auth-1234", "DB_PASSWD": "pw-123456",
               "SHORT_SECRET": "1234567", "HOME": "/home/someone", "X_CREDENTIAL": "cred-1234"}
        self.assertEqual(set(runtimes._secrets(env)), {"tok-12345", "key-12345", "auth-1234", "pw-123456", "cred-1234"})

    def test_a_model_name_equal_to_a_secret_is_masked_in_the_who_line(self):
        with mock.patch.dict(os.environ, {"TEST_TOKEN": "reviewer-local"}):
            m = self.claude("reviewer-local", [CLAUDE_OK[1]])
            req = self.req()
            runtimes.call(m, req)
            req2 = self.req("logs/empty.txt")
            empty = self.model("reviewer-local", "claude-code", self.script(emitter([])))
            with self.assertRaises(runtimes.AgentError):
                runtimes.call(empty, req2)
        self.assertEqual(req2.log.with_suffix(".stream").read_text(), "#who\t***\n")
        self.assertNotIn("reviewer-local", req.log.with_suffix(".stream").read_text())

    def test_a_secret_formed_by_json_escaping_drops_the_line(self):
        secret = "abcd\\n1234"  # a literal backslash
        evts = [{"type": "assistant", "message": {"content": [{"type": "text", "text": "abcd\n1234"}]}},
                {"type": "assistant", "message": {"content": [{"type": "text", "text": "fine"}]}}, CLAUDE_OK[1]]
        with mock.patch.dict(os.environ, {"ODD_SECRET": secret}):
            m = self.claude("model-a", evts)
            req = self.req()
            runtimes.call(m, req)
        stream = req.log.with_suffix(".stream")
        self.assertEqual(events(stream)[:2], [{}, {"type": "assistant", "message": {"content": [
            {"type": "text", "text": "fine"}]}}])
        self.assertNotIn(secret, stream.read_text())

    def test_a_line_whose_stamp_holds_a_secret_is_withheld_and_stops_the_stream(self):  # G12
        evts = [{"type": "system", "subtype": "init"}, {"type": "assistant", "message": {"content": [
            {"type": "text", "text": "hi"}]}}, CLAUDE_OK[1]]
        m = self.claude("model-a", evts)
        req = self.req()
        writes = []

        def counting(f, data):
            writes.append(data)
            REAL_STREAM_WRITE(f, data)

        with mock.patch.dict(os.environ, {"API_TOKEN": "1700000000"}), \
                mock.patch.object(runtimes, "_stream_write", counting), \
                mock.patch.object(runtimes.time, "time", return_value=1700000000.0):
            reply = runtimes.call(m, req)
        self.assertEqual((reply.session_id, reply.text), ("s1", "ok"))
        data = req.log.with_suffix(".stream").read_bytes()
        self.assertNotIn(b"1700000000", data)
        self.assertEqual(data, b"#who\tmodel-a\n")  # no event line, not even in part
        self.assertEqual(writes, [b"#who\tmodel-a\n"])  # nothing written after the withheld line
        self.assertIn('"result": "ok"', req.log.read_text())
        [obs] = mf.load(mf.scope(m))
        self.assertTrue(obs.ok)

    def test_a_who_line_that_still_holds_a_secret_is_withheld(self):  # G12, the #who fallback
        m = self.claude("model-alpha")
        req = self.req()
        with mock.patch.dict(os.environ, {"NAME_TOKEN": "model-alpha", "ODD_SECRET": "#who\t***"}):
            self.assertEqual(runtimes.call(m, req).text, "ok")
        self.assertEqual(req.log.with_suffix(".stream").read_bytes(), b"")

    def test_model_text_that_repeats_the_prompt_is_stored_masked_only(self):  # G13
        prompt = "Please read notes.txt and summarize it."
        m = self.claude("model-a", CLAUDE_OK, echo=True)
        req = self.req(prompt=prompt)
        runtimes.call(m, req)
        stream = req.log.with_suffix(".stream")
        self.assertEqual(events(stream), [
            {"type": "assistant", "message": {"content": [{"type": "text", "text": prompt}]}},
            {"type": "system", "subtype": "init"},
            {"type": "result", "subtype": "success", "is_error": False}])
        self.assertEqual(stream.read_text().count(prompt), 1)  # only in the model's own text field

    def test_kept_strings_are_masked(self):
        evts = [{"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": "curl -H 'x: s3cret-value-9'"}}]}}, CLAUDE_OK[1]]
        with mock.patch.dict(os.environ, {"SVC_KEY": "s3cret-value-9"}):
            m = self.claude("model-a", evts)
            req = self.req()
            runtimes.call(m, req)
        stream = req.log.with_suffix(".stream")
        self.assertNotIn("s3cret-value-9", stream.read_text())
        self.assertEqual(events(stream)[0]["message"]["content"][0]["input"]["command"], "curl -H 'x: ***'")

    def test_a_secret_split_across_agy_text_deltas_is_never_written(self):
        secret = "dummy-key-1234"
        deltas = ["hello dum", "my-k", "ey-1234 and ", "***", "*****", " bye dummy-"]
        evts = [{"event": "step_update", "step_update": {"step_index": 3, "text_delta": t}} for t in deltas]
        with mock.patch.dict(os.environ, {"A_TOKEN": secret, "B_TOKEN": "********"}):
            m = self.model("model-a", "agy-cli", self.script(emitter(evts + AGY_OK[1:])))
            req = self.req()
            self.assertEqual(runtimes.call(m, req).text, "agy ok")
        stream = req.log.with_suffix(".stream")
        text = stream.read_text()
        joined = "".join(e["step_update"]["text_delta"] for e in events(stream) if "step_update" in e)
        for s in (secret, "********"):
            self.assertNotIn(s, text)
            self.assertNotIn(s, joined)
            for n in range(1, len(s)):
                self.assertFalse(joined.endswith(s[:n]), (joined, s[:n]))
        self.assertTrue(joined.startswith("hello ***"))

    def test_reducer_text_delta_holds_back_a_possible_secret_start(self):
        r = runtimes._StreamReducer(("dummy-key-1234",))

        def delta(step, t):
            return r.reduce(json.dumps({"event": "step_update",
                                        "step_update": {"step_index": step, "text_delta": t}}))["step_update"]["text_delta"]

        self.assertEqual(delta(1, "say dum"), "say ")
        self.assertEqual(delta(2, "other"), "other")  # per step
        self.assertEqual(delta(1, "my-key-1234!"), "***!")


class WriteFailureTest(StreamTestBase):
    def _failing_at(self, n: int, stored: int | None = None):
        """A _stream_write whose n-th call stores `stored` bytes of its line (None: nothing) and raises."""
        calls = []

        def fake(f, data):
            calls.append(data)
            if len(calls) == n:
                if stored:
                    f.write(data[:stored])  # a negative count: all but that many bytes
                raise OSError("disk full")
            REAL_STREAM_WRITE(f, data)
        return fake, calls

    def test_stream_write_treats_a_short_write_as_a_failure(self):
        class Short:
            def write(self, data):
                return len(data) - 1
        with self.assertRaises(OSError):
            runtimes._stream_write(Short(), b"abc")

    def test_a_failed_write_stops_the_stream_and_keeps_the_outcome(self):
        evts = [{"type": "system", "subtype": "init"}, {"type": "system", "subtype": "x"}, CLAUDE_OK[1]]
        fake, calls = self._failing_at(2)
        m = self.claude("model-a", evts)
        req = self.req()
        with mock.patch.object(runtimes, "_stream_write", fake):
            reply = runtimes.call(m, req)
        self.assertEqual((reply.session_id, reply.text), ("s1", "ok"))
        self.assertEqual(len(calls), 2)  # nothing after the failure
        self.assertEqual(req.log.with_suffix(".stream").read_text(), "#who\tmodel-a\n")
        [obs] = mf.load(mf.scope(m))
        self.assertTrue(obs.ok)

    def test_a_short_write_leaves_at_most_one_fragment(self):
        class Half:
            def __init__(self, f):
                self.f = f

            def write(self, data):
                return self.f.write(data[: len(data) // 2])

        calls = []

        def fake(f, data):
            calls.append(data)
            REAL_STREAM_WRITE(Half(f) if len(calls) == 2 else f, data)

        m = self.claude("model-a", [{"type": "system", "subtype": "init"}] + CLAUDE_OK)
        req = self.req()
        with mock.patch.object(runtimes, "_stream_write", fake):
            self.assertEqual(runtimes.call(m, req).text, "ok")
        self.assertEqual(len(calls), 2)
        text = req.log.with_suffix(".stream").read_text()
        self.assertTrue(text.startswith("#who\tmodel-a\n"))
        self.assertFalse(text.endswith("\n"))
        self.assertEqual(text.count("\n"), 1)

    def test_a_later_call_with_the_same_log_starts_the_stream_anew(self):  # G9
        fake, _ = self._failing_at(3, stored=-1)
        req = self.req("logs/contract.txt")
        with mock.patch.object(runtimes, "_stream_write", fake):
            self.assertEqual(runtimes.call(self.claude("model-alpha", [{"type": "system", "subtype": "a1"},
                                                                       {"type": "system", "subtype": "a2"}]
                                                       + CLAUDE_OK[1:]), req).text, "ok")
        stream = req.log.with_suffix(".stream")
        first = stream.read_text()
        self.assertTrue(first.startswith("#who\tmodel-alpha\n") and not first.endswith("\n"))
        self.assertIn("a2", first.rsplit("\n", 1)[1])  # the fragment
        self.assertEqual(runtimes.call(self.claude("model-beta", CLAUDE_OK), req).text, "ok")
        text = stream.read_text()
        self.assertTrue(text.startswith("#who\tmodel-beta\n"))
        self.assertNotIn("alpha", text)
        self.assertNotIn("a1", text)
        self.assertNotIn("a2", text)
        self.assertEqual(len(complete_lines(stream)), 1 + len(CLAUDE_OK))
        self.assertTrue(text.endswith("\n"))
        self.assertEqual(stat.S_IMODE(stream.stat().st_mode), 0o600)


class DecoupledWriterTest(StreamTestBase):
    """Stream writes run in their own thread: a blocked or failing write never holds up the call (G9, G10)."""

    def _blocking_at(self, n: int, release: threading.Event):
        """A _stream_write whose n-th call blocks until `release` is set, then raises; earlier calls write."""
        calls: list[bytes] = []
        state = {"released": None, "failed": threading.Event()}

        def fake(f, data):
            calls.append(data)
            if len(calls) == n:
                state["released"] = release.wait(60)  # False only if the test never released it
                state["failed"].set()
                raise OSError("disk stalled, then failed")
            REAL_STREAM_WRITE(f, data)
        return fake, calls, state

    def _big_claude(self) -> Model:
        """A fake claude that prints over 1 MiB of valid events, then its terminal result, and exits 0."""
        body = ("import json, sys\nsys.stdin.read()\n"
                "line = json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'x' * 1000}]}})\n"
                "for _ in range(1500):\n    print(line)\n"
                f"print(json.dumps({CLAUDE_OK[1]!r}))\nsys.exit(0)\n")
        return self.model("model-a", "claude-code", self.script(body))

    def _big_output_with_a_write_blocked_past_the_timeout(self, n: int, before: str):
        release = threading.Event()
        fake, calls, state = self._blocking_at(n, release)
        req = self.req(timeout_s=2)
        timer = threading.Timer(req.timeout_s + 0.5, release.set)  # set only after req.timeout_s has passed
        self.addCleanup(timer.cancel)
        with mock.patch.object(runtimes, "_stream_write", fake):
            start = time.monotonic()
            timer.start()
            reply = runtimes.call(self._big_claude(), req)
            elapsed = time.monotonic() - start
            self.assertTrue(state["failed"].wait(30))
            time.sleep(0.2)  # the writer stops after the failure: no further write
        self.assertEqual((reply.session_id, reply.text), ("s1", "ok"))
        self.assertLess(elapsed, req.timeout_s + runtimes._DRAIN_S + 5)
        self.assertTrue(state["released"])
        self.assertEqual(len(calls), n)
        log = req.log.read_text()
        self.assertEqual(log.count("x" * 1000), 1500)  # the call log holds the full stdout
        self.assertIn('"type": "result"', log)
        self.assertEqual(req.log.with_suffix(".stream").read_text(), before)

    def test_a_who_write_blocked_past_the_timeout_never_holds_up_stdout(self):  # G9
        self._big_output_with_a_write_blocked_past_the_timeout(1, "")

    def test_an_event_write_blocked_past_the_timeout_never_holds_up_stdout(self):  # G9
        self._big_output_with_a_write_blocked_past_the_timeout(2, "#who\tmodel-a\n")

    def test_the_call_returns_while_a_delayed_write_is_still_pending_then_fails(self):  # G10
        release = threading.Event()
        fake, calls, state = self._blocking_at(2, release)
        m = self.claude("model-a", [{"type": "system", "subtype": "init"}] + CLAUDE_OK)
        req = self.req()
        drain_s = 1.0  # large next to scheduler delays under a parallel `make verify`
        with mock.patch.object(runtimes, "_stream_write", fake), mock.patch.object(runtimes, "_DRAIN_S", drain_s):
            start = time.monotonic()
            reply = runtimes.call(m, req)
            elapsed = time.monotonic() - start
            returned_while_blocked = not release.is_set() and not state["failed"].is_set()
            release.set()  # only now does the pending write go on, and fail
            self.assertTrue(state["failed"].wait(30))
            time.sleep(0.2)
        self.assertTrue(returned_while_blocked)
        [obs] = mf.load(mf.scope(m))
        self.assertTrue(obs.ok)
        # The drain is bounded by the configured limit, measured on the drain itself: obs.elapsed_s is what the
        # call measured before it drained the writer (t0 -> done, runtimes.py:408), so subtracting it from the
        # whole call isolates the drain and cancels the fake child's spawn. The writer is still blocked at return,
        # so the join waited the full window (>= the limit) and no longer: a join of twice the limit or more (let
        # alone ten times) fails the bound below, which a spawn-overhead allowance on the whole call could not
        # catch. The bound is proportional to the limit so that load-induced scheduler delays stay well inside it.
        drain = elapsed - obs.elapsed_s
        self.assertGreaterEqual(drain, drain_s)
        self.assertLess(drain, 2 * drain_s)
        self.assertEqual((reply.session_id, reply.text), ("s1", "ok"))
        self.assertTrue(state["released"])
        self.assertEqual(len(calls), 2)  # nothing written after the failure
        self.assertEqual(req.log.with_suffix(".stream").read_text(), "#who\tmodel-a\n")
        self.assertIn('"result": "ok"', req.log.read_text())

    def test_a_timeout_does_not_wait_for_a_blocked_writer(self):  # G10, timeout path
        release = threading.Event()
        self.addCleanup(release.set)
        fake, calls, state = self._blocking_at(2, release)
        body = ("import json, sys, time\nsys.stdin.read()\n"
                "print(json.dumps({'type': 'system', 'subtype': 'init'}), flush=True)\ntime.sleep(30)\n")
        m = self.model("model-a", "claude-code", self.script(body))
        req = self.req(timeout_s=1)
        with mock.patch.object(runtimes, "_stream_write", fake), mock.patch.object(runtimes, "_DRAIN_S", 0.2):
            start = time.monotonic()
            with self.assertRaises(runtimes.AgentError) as cm:
                runtimes.call(m, req)
            elapsed = time.monotonic() - start
            self.assertFalse(release.is_set())
        self.assertEqual(cm.exception.kind, "timeout")
        self.assertLess(elapsed, req.timeout_s + 5)


class OpenFailureTest(StreamTestBase):
    def _first_call(self):
        req = self.req("logs/l.txt")
        runtimes.call(self.claude("model-a"), req)
        stream = req.log.with_suffix(".stream")
        self.assertTrue(stream.read_text().startswith("#who\tmodel-a\n"))
        return req, stream

    def test_a_failed_open_removes_the_earlier_stream_and_keeps_the_outcome(self):  # G13 (C7)
        req, stream = self._first_call()

        def opener(path, flags, mode=0o777, **kw):
            if str(path) == str(stream):
                raise OSError(errno.EIO, "no")
            return REAL_OPEN(path, flags, mode, **kw)

        with mock.patch("agentkit.runtimes.os.open", side_effect=opener):
            reply = runtimes.call(self.claude("model-b"), req)
        self.assertEqual((reply.session_id, reply.text), ("s1", "ok"))
        self.assertIn("--- prompt\nDo it.\n", req.log.read_text())
        self.assertFalse(os.path.lexists(stream))

    def test_an_earlier_stream_that_cannot_be_removed_stays_unchanged(self):  # G13 (C7), second variant
        req, stream = self._first_call()
        before = stream.read_bytes()

        def unlinker(path, *a, **kw):
            if str(path) == str(stream):
                raise PermissionError(errno.EACCES, "no")
            return REAL_UNLINK(path, *a, **kw)

        with mock.patch("agentkit.runtimes.os.unlink", side_effect=unlinker):
            reply = runtimes.call(self.claude("model-b"), req)
        self.assertEqual(reply.text, "ok")
        self.assertEqual(stream.read_bytes(), before)
        self.assertTrue(before.startswith(b"#who\tmodel-a\n"))

    def test_a_failed_chmod_and_a_failed_cleanup_leave_an_empty_file(self):  # G15 (C9)
        req, stream = self._first_call()
        stream_fds, unlinks, failed = [], [], []

        def opener(path, flags, mode=0o777, **kw):
            fd = REAL_OPEN(path, flags, mode, **kw)
            if str(path) == str(stream):
                stream_fds.append(fd)
            return fd

        def chmodder(fd, mode):
            if fd in stream_fds and not failed:  # once: the fd number may be reused by the call log
                failed.append(fd)
                raise OSError(errno.EPERM, "no")
            return REAL_FCHMOD(fd, mode)

        def unlinker(path, *a, **kw):
            if str(path) == str(stream):
                unlinks.append(path)
                if len(unlinks) == 2:
                    raise OSError(errno.EIO, "no")
            return REAL_UNLINK(path, *a, **kw)

        with mock.patch("agentkit.runtimes.os.open", side_effect=opener), \
                mock.patch("agentkit.runtimes.os.fchmod", side_effect=chmodder), \
                mock.patch("agentkit.runtimes.os.unlink", side_effect=unlinker):
            reply = runtimes.call(self.claude("model-b"), req)
        self.assertEqual(reply.text, "ok")
        self.assertEqual((len(failed), len(unlinks)), (1, 2))
        self.assertEqual(stream.stat().st_size, 0)

    def test_an_incomplete_header_that_cannot_be_removed_stays_byte_for_byte(self):  # G16 (C10)
        def partial(f, data):
            f.write(b"#wh")
            raise OSError("disk full")

        req = self.req("logs/l.txt")
        with mock.patch.object(runtimes, "_stream_write", partial):
            self.assertEqual(runtimes.call(self.claude("model-a"), req).text, "ok")
        stream = req.log.with_suffix(".stream")
        self.assertEqual(stream.read_bytes(), b"#wh")

        def unlinker(path, *a, **kw):
            if str(path) == str(stream):
                raise PermissionError(errno.EACCES, "no")
            return REAL_UNLINK(path, *a, **kw)

        with mock.patch("agentkit.runtimes.os.unlink", side_effect=unlinker):
            self.assertEqual(runtimes.call(self.claude("model-b"), req).text, "ok")
        self.assertEqual(stream.read_bytes(), b"#wh")


class PrivateFilesTest(StreamTestBase):
    def _check_preexisting(self, model: Model):  # G14 (C8)
        req = self.req("logs/l.txt")
        req.log.parent.mkdir(parents=True)
        stream = req.log.with_suffix(".stream")
        for p in (req.log, stream):
            p.write_text("old")
            p.chmod(0o644)
        seen = []

        def opener(path, flags, mode=0o777, **kw):
            fd = REAL_OPEN(path, flags, mode, **kw)
            if str(path) in (str(req.log), str(stream)):
                seen.append((str(path), flags, stat.S_IMODE(os.fstat(fd).st_mode)))
            return fd

        with mock.patch("agentkit.runtimes.os.open", side_effect=opener):
            runtimes.call(model, req)
        self.assertEqual({p for p, _, _ in seen}, {str(req.log), str(stream)})
        for _, flags, mode in seen:
            self.assertEqual(mode, 0o600)
            self.assertEqual(flags & (os.O_CREAT | os.O_EXCL), os.O_CREAT | os.O_EXCL)
            self.assertFalse(flags & os.O_TRUNC)
        for p in (req.log, stream):
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
            self.assertNotIn("old", p.read_text())

    def test_preexisting_files_are_replaced_with_private_ones_claude(self):
        self._check_preexisting(self.claude())

    def test_preexisting_files_are_replaced_with_private_ones_codex(self):
        self._check_preexisting(self.model("model-x", "codex-cli", self.script(
            emitter([{"type": "thread.started"}], codex_last="codex answer"))))

    @unittest.skipIf(os.geteuid() == 0, "root may write in a read-only directory")
    def test_a_private_log_in_a_read_only_directory_is_written_in_place(self):
        req = self.req("logs/l.txt")
        req.log.parent.mkdir(parents=True)
        for mode in (0o600, 0o644):
            with self.subTest(mode=mode):
                req.log.write_text("old " * 100)
                req.log.chmod(mode)
                req.log.parent.chmod(0o555)
                try:
                    self.assertEqual(runtimes.call(self.claude(), req).text, "ok")
                finally:
                    req.log.parent.chmod(0o755)
                text = req.log.read_text()
                # The recorded paths lie under $TMPDIR, which may hold "old"; a correct log ends at the fake's empty
                # stderr, so any stale tail of the old content, down to one byte, fails the endswith check.
                body = text.replace(str(self.base), "")
                self.assertTrue(text.startswith("$ ") and "--- stdout" in text
                                and text.endswith("\n--- stderr\n") and "old old" not in body)
                self.assertEqual(stat.S_IMODE(req.log.stat().st_mode), 0o600)

    @unittest.skipIf(os.geteuid() == 0, "root may write a 0444 file")
    def test_a_read_only_call_log_fails_as_before(self):  # G17 (C11)
        req = self.req("logs/l.txt")
        req.log.parent.mkdir(parents=True)
        req.log.write_text("old")
        req.log.chmod(0o444)
        with self.assertRaises(PermissionError) as before:
            req.log.write_text("new")
        m = self.claude()
        with self.assertRaises(PermissionError) as ctx:
            runtimes.call(m, req)
        self.assertEqual(ctx.exception.errno, errno.EACCES)
        self.assertEqual(before.exception.errno, errno.EACCES)
        self.assertEqual(req.log.read_text(), "old")
        self.assertEqual(stat.S_IMODE(req.log.stat().st_mode), 0o444)
        [obs] = mf.load(mf.scope(m))
        self.assertFalse(obs.ok)


class ResultLineTest(StreamTestBase):
    """The final result comes from the last result line; model facts read the same object as before."""

    def _kind(self, model: Model) -> str:
        with self.assertRaises(runtimes.AgentError) as ctx:
            runtimes.call(model, self.req())
        return ctx.exception.kind

    def test_claude_error_kinds(self):  # G7, G12
        limit = "You've hit your usage limit. Try again at 2:12 PM."
        cases = [
            ({"type": "result", "is_error": True, "errors": [limit]}, "rate_limited"),
            ({"type": "result", "is_error": True, "errors": ["max_output_tokens"]}, "agent_error"),
            ({"type": "result", "is_error": True, "result": "exceeded the 16384 output token maximum."}, "output_cap"),
            ({"type": "result", "is_error": True, "result": "exceeded the output token maximum", "errors": [limit]},
             "output_cap"),
            ({"type": "result", "is_error": True, "errors": ["boom", 3]}, "agent_error"),
            ({"type": "result", "is_error": True, "result": "boom", "errors": "429 rate limit"}, "agent_error"),
            # a non-empty result text takes precedence over `errors`: another error stays an agent_error
            ({"type": "result", "is_error": True, "result": "boom", "errors": [limit]}, "agent_error"),
            ({"type": "result", "is_error": True, "result": "", "errors": [limit]}, "rate_limited"),
            ({"type": "result", "is_error": True, "result": None, "errors": [limit]}, "rate_limited"),
        ]
        for line, kind in cases:
            with self.subTest(line=line):
                self.assertEqual(self._kind(self.claude("model-c", [{"type": "system"}, line])), kind)
        with self.assertRaises(runtimes.AgentError) as ctx:
            runtimes.call(self.claude("model-c", [cases[0][0]]), self.req())
        self.assertIn("Try again at 2:12 PM", str(ctx.exception))

    def test_claude_without_a_result_line_is_an_agent_error(self):
        self.assertEqual(self._kind(self.claude("model-c", [{"type": "system"}, "garbage"])), "agent_error")
        self.assertEqual(self._kind(self.claude("model-c", [], stderr="429 Too Many Requests", code=1)), "rate_limited")

    def test_claude_streamed_text_mentioning_a_limit_is_an_agent_error(self):  # G1
        # With no result line, the kind and the message are on stderr only: the streamed model text may
        # mention a limit ("you hit your rate limit") but must not decide the kind, nor be unmasked.
        m = self.claude("model-c", [{"type": "assistant", "message": {"content": [
            {"type": "text", "text": "you hit your rate limit, quota exceeded, 429"}]}}])
        with self.assertRaises(runtimes.AgentError) as ctx:
            runtimes.call(m, self.req())
        self.assertEqual(ctx.exception.kind, "agent_error")
        self.assertNotIn("rate limit", str(ctx.exception))
        # A limit on stderr is still reported and its words reach the message -- but never the model text.
        m2 = self.claude("model-c", [{"type": "assistant", "message": {"content": [
            {"type": "text", "text": "MODEL_SECRET_OUTPUT_XYZ"}]}}], stderr="429 Too Many Requests", code=1)
        with self.assertRaises(runtimes.AgentError) as ctx:
            runtimes.call(m2, self.req())
        self.assertEqual(ctx.exception.kind, "rate_limited")
        self.assertIn("429 Too Many Requests", str(ctx.exception))
        self.assertNotIn("MODEL_SECRET_OUTPUT_XYZ", str(ctx.exception))

    def test_agy_error_kinds(self):  # G7
        def agy(error: str) -> Model:
            return self.model("model-g", "agy-cli", self.script(emitter(
                [{"event": "init"}, {"event": "result", "result": {"status": "ERROR", "error": error}}], code=1)))
        self.assertEqual(self._kind(agy("You've hit your usage limit.")), "rate_limited")
        self.assertEqual(self._kind(agy("something broke")), "unavailable")
        label = self.model("model-g", "agy-cli", self.script(emitter(  # the status label on stderr, its code inside
            [{"event": "result", "result": {"status": "ERROR", "error": "429"}}], stderr="request failed: status", code=1)))
        self.assertEqual(self._kind(label), "rate_limited")
        status = self.model("model-g", "agy-cli", self.script(emitter(
            [{"event": "result", "result": {"status": "ERROR", "error": "quota exceeded"}}])))
        self.assertEqual(self._kind(status), "rate_limited")  # the status path, as before
        # the reverse split: the bare code on stderr and a non-limit phrase in the terminal error. The space
        # between them keeps the code's word boundary, so the limit still reads as a limit (G7).
        code_split = self.model("model-g", "agy-cli", self.script(emitter(
            [{"event": "result", "result": {"status": "ERROR", "error": "Request rejected"}}],
            stderr="HTTP 429", code=1)))
        self.assertEqual(self._kind(code_split), "rate_limited")
        # the reverse split with a trailing label: the label ends its own whitespace and the bare code sits
        # inside. stderr is stripped before the single join space, so the label stays within the classifier's
        # few-non-word-char allowance of the code ("status: 429", not "status: \n 429").
        label_ws = self.model("model-g", "agy-cli", self.script(emitter(
            [{"event": "result", "result": {"status": "ERROR", "error": "429"}}],
            stderr="request failed: status: \n", code=1)))
        self.assertEqual(self._kind(label_ws), "rate_limited")
        # the minimal form of the same split: colon+space+newline alone already use the classifier's whole
        # non-word-char allowance, so the join space would push the code past it; only the strip saves the match.
        label_ws2 = self.model("model-g", "agy-cli", self.script(emitter(
            [{"event": "result", "result": {"status": "ERROR", "error": "429"}}],
            stderr="status: \n", code=1)))
        self.assertEqual(self._kind(label_ws2), "rate_limited")
        self.assertEqual(self._kind(self.model("model-g", "agy-cli", self.script(emitter([{"event": "init"}])))),
                         "unavailable")

    def test_parsers_get_the_result_object_on_every_path(self):
        claude_result = {"type": "result", "is_error": False, "result": "ok", "session_id": "s",
                         "usage": {"input_tokens": 11, "output_tokens": 22},
                         "modelUsage": {"mid": {"contextWindow": 65536, "maxOutputTokens": 8192}}}
        agy_inner = {"conversation_id": "c", "status": "SUCCESS", "response": "r",
                     "usage": {"input_tokens": 5, "output_tokens": 6}}
        codex_events = [{"type": "thread.started"}, {"type": "turn.completed",
                                                     "usage": {"input_tokens": 7, "output_tokens": 8}}]
        cases = [
            ("from_claude", Model(name="model-c", runtime="claude-code", family="f", model_id="mid", command_name=str(
                self.script(emitter([{"type": "system"}, claude_result, "trailing"])))),
             json.dumps(claude_result), (11, 22)),
            ("from_agy", self.model("model-g", "agy-cli", self.script(emitter(
                [{"event": "init"}, {"event": "result", "result": agy_inner}]))), json.dumps(agy_inner), (5, 6)),
            ("from_codex", self.model("model-x", "codex-cli", self.script(emitter(codex_events, codex_last="x"))),
             "".join(json.dumps(e) + "\n" for e in codex_events), (7, 8)),
        ]
        for parser, model, expected, tokens in cases:
            with self.subTest(parser=parser):
                seen = []
                orig = getattr(mf, parser)

                def spy(scope, model_id, outcome, stdout, *, at, concurrent=0, _orig=orig):
                    seen.append(stdout)
                    return _orig(scope, model_id, outcome, stdout, at=at, concurrent=concurrent)

                with mock.patch.object(mf, parser, side_effect=spy):
                    runtimes.call(model, self.req(f"logs/{parser}.txt"))
                self.assertEqual(seen, [expected])
                [obs] = mf.load(mf.scope(model))
                self.assertEqual((obs.ok, obs.input_tokens, obs.output_tokens), (True, *tokens))
                if parser == "from_claude":
                    self.assertEqual((obs.stated_context_window, obs.stated_max_output_tokens), (65536, 8192))

    def test_the_timeout_path_gives_the_parser_the_result_read_so_far(self):
        seen = []
        orig = mf.from_claude

        def spy(scope, model_id, outcome, stdout, *, at, concurrent=0):
            seen.append(stdout)
            return orig(scope, model_id, outcome, stdout, at=at, concurrent=concurrent)

        m = self.model("model-c", "claude-code", self.script(
            "import json, time\nprint(json.dumps({'type': 'system'}), flush=True)\ntime.sleep(30)\n"))
        with mock.patch.object(mf, "from_claude", side_effect=spy):
            with self.assertRaises(runtimes.AgentError):
                runtimes.call(m, self.req(timeout_s=1))
        self.assertEqual(seen, [""])


if __name__ == "__main__":
    unittest.main()
