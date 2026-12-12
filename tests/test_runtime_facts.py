"""Runtime adapters record one observation per started call into agentkit/modelfacts.py."""

import contextlib
import fcntl
import importlib.util
import io
import json
import os
import stat
import subprocess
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
from agentkit import panes, registry, runtimes  # noqa: E402
from agentkit.registry import Model  # noqa: E402


def _make_script(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{body}")
    path.chmod(0o755)
    return path


class ScopeTest(unittest.TestCase):
    """Scopes match the proxy's upstream host:port (adapters/anthropic_proxy.py) and carry no secrets."""

    def _proxy_host_port(self, endpoint: str) -> str:
        spec = importlib.util.spec_from_file_location("_test_anthropic_proxy", runtimes.PROXY)
        assert spec is not None and spec.loader is not None
        with mock.patch.dict(os.environ, {"AGEHA_PROXY_UPSTREAM": endpoint}):
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        host = f"[{mod.UPSTREAM_HOST}]" if ":" in mod.UPSTREAM_HOST else mod.UPSTREAM_HOST
        return f"{host}:{mod.UPSTREAM_PORT}"

    def test_scope_examples_and_proxy_agreement(self):
        cases = [
            ("https://alice:secret@example.test/v1?key=x", "claude-code:example.test:80"),
            ("http://example.test", "claude-code:example.test:80"),
            ("http://Example.test:80", "claude-code:example.test:80"),
            ("https://example.test/v1", "claude-code:example.test:80"),
            ("http://example.test:8081/token/secret-value", "claude-code:example.test:8081"),
            ("http://10.0.0.5:8081", "claude-code:10.0.0.5:8081"),
            ("http://[::1]:8081", "claude-code:[::1]:8081"),
        ]
        for endpoint, expected in cases:
            with self.subTest(endpoint=endpoint):
                m = Model(name="local", runtime="claude-code", family="f", endpoint=endpoint, proxy_port=8898)
                sc = mf.scope(m)
                self.assertEqual(sc, expected)
                self.assertEqual(sc.split(":", 1)[1], self._proxy_host_port(endpoint))
                for secret in ("alice", "secret", "secret-value", "key=x"):
                    self.assertNotIn(secret, sc)

    def test_non_endpoint_scope_uses_runtime_and_model_name(self):
        self.assertEqual(mf.scope(Model(name="m", runtime="codex-cli", family="f")), "codex-cli:m")


class RuntimeFactsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.facts = self.base / "facts"
        self.facts.mkdir()
        for patch in (mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": str(self.facts)}),
                      mock.patch.object(runtimes, "_RECORD_WARNED", False)):
            patch.start()
            self.addCleanup(patch.stop)

    def _req(self, name: str = "call", **kw) -> runtimes.Request:
        return runtimes.Request("Do it.", self.base, self.base / f"{name}.log", **kw)

    def _model(self, name: str, runtime: str, cmd: Path | str, **kw) -> Model:
        return Model(name=name, runtime=runtime, family="f", command_name=str(cmd), **kw)

    def test_successful_calls_for_all_three_runtimes_record_usage(self):
        claude_fake = _make_script(
            self.base / "fake-claude",
            "import json\nprint(json.dumps({'type': 'result', 'is_error': False, 'session_id': 's1', 'result': 'ok', "
            "'usage': {'input_tokens': 11, 'output_tokens': 22}, "
            "'modelUsage': {'mid-1': {'contextWindow': 65536, 'maxOutputTokens': 8192}}}))\n",
        )
        codex_fake = _make_script(
            self.base / "fake-codex",
            "import json, sys; from pathlib import Path\nargs = sys.argv[1:]\nassert '--json' in args, args\n"
            "Path(args[args.index('-o') + 1]).write_text('codex answer')\n"
            "print(json.dumps({'type': 'thread.started', 'thread_id': 't1'}))\n"
            "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 33, 'output_tokens': 44}}))\n",
        )
        agy_fake = _make_script(
            self.base / "fake-agy",
            "import json\nprint(json.dumps({'event': 'init'}))\n"
            "print(json.dumps({'event': 'result', 'result': {'conversation_id': 'c1', 'status': 'SUCCESS', "
            "'response': 'agy answer', 'usage': {'input_tokens': 55, 'output_tokens': 66}}}))\n",
        )

        m_claude = self._model("mc", "claude-code", claude_fake, model_id="mid-1")
        self.assertEqual(runtimes.call(m_claude, self._req("claude")).text, "ok")
        [obs_c] = mf.load(mf.scope(m_claude))
        self.assertTrue(obs_c.ok)
        self.assertEqual((obs_c.input_tokens, obs_c.output_tokens), (11, 22))
        self.assertEqual((obs_c.stated_context_window, obs_c.stated_max_output_tokens), (65536, 8192))
        self.assertGreater(obs_c.elapsed_s, 0.0)

        m_codex = self._model("mx", "codex-cli", codex_fake)
        self.assertEqual(runtimes.call(m_codex, self._req("codex")).text, "codex answer")
        [obs_x] = mf.load(mf.scope(m_codex))
        self.assertTrue(obs_x.ok)
        self.assertEqual((obs_x.input_tokens, obs_x.output_tokens), (33, 44))

        m_agy = self._model("ma", "agy-cli", agy_fake)
        self.assertEqual(runtimes.call(m_agy, self._req("agy")).text, "agy answer")
        [obs_a] = mf.load(mf.scope(m_agy))
        self.assertTrue(obs_a.ok)
        self.assertEqual((obs_a.input_tokens, obs_a.output_tokens), (55, 66))

    def test_failing_calls_record_ok_false_and_preserve_error_kind(self):
        cases = [
            ("mc1", "claude-code", "import sys\nsys.stderr.write('boom')\nsys.exit(1)\n", "agent_error", False),
            ("mc2", "claude-code",
             "import json\nprint(json.dumps({'type': 'result', 'is_error': True, "
             "'result': 'Context size has been exceeded.'}))\n", "agent_error", True),
            ("mx1", "codex-cli", "import sys\nsys.stderr.write('nope')\nsys.exit(1)\n", "unavailable", False),
            ("ma1", "agy-cli", "import sys\nsys.stderr.write('nope')\nsys.exit(1)\n", "unavailable", False),
        ]
        for name, runtime, script_body, expected_kind, expected_overflow in cases:
            with self.subTest(name=name):
                m = self._model(name, runtime, _make_script(self.base / f"fake-{name}", script_body))
                with self.assertRaises(runtimes.AgentError) as ctx:
                    runtimes.call(m, self._req(name))
                self.assertEqual(ctx.exception.kind, expected_kind)
                [obs] = mf.load(mf.scope(m))
                self.assertFalse(obs.ok)
                self.assertEqual(obs.overflow, expected_overflow)

    def test_claude_exit_one_with_valid_result_returns_reply_and_records_ok_true(self):
        fake = _make_script(
            self.base / "claude-exit1-ok",
            "import json, sys\n"
            "print(json.dumps({'type': 'result', 'is_error': False, 'result': 'ok', "
            "'usage': {'input_tokens': 3, 'output_tokens': 4}}))\n"
            "sys.exit(1)\n",
        )
        m = self._model("mc-ok1", "claude-code", fake)
        self.assertEqual(runtimes.call(m, self._req("ok1")).text, "ok")
        [obs] = mf.load(mf.scope(m))
        self.assertTrue(obs.ok)
        self.assertEqual((obs.input_tokens, obs.output_tokens), (3, 4))

    def test_codex_missing_output_file_and_turn_failed_stdout(self):
        no_file = _make_script(
            self.base / "codex-no-o",
            "import json\nprint(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 10, 'output_tokens': 5}}))\n",
        )
        m1 = self._model("mx-no-o", "codex-cli", no_file)
        with self.assertRaises(runtimes.AgentError) as ctx:
            runtimes.call(m1, self._req("x-no-o"))
        self.assertEqual(ctx.exception.kind, "unavailable")
        [o1] = mf.load(mf.scope(m1))
        self.assertFalse(o1.ok)
        self.assertEqual((o1.input_tokens, o1.output_tokens), (10, 5))

        turn_failed = _make_script(
            self.base / "codex-turn-failed",
            "import json, sys\nprint(json.dumps({'type': 'turn.started'}))\n"
            "print(json.dumps({'type': 'turn.failed', 'error': {'message': 'prompt is too long: 900 tokens > 800 maximum'}}))\n"
            "sys.exit(1)\n",
        )
        m2 = self._model("mx-tf", "codex-cli", turn_failed)
        with self.assertRaises(runtimes.AgentError) as ctx:
            runtimes.call(m2, self._req("x-tf"))
        self.assertEqual(ctx.exception.kind, "unavailable")
        self.assertIn("prompt is too long: 900 tokens > 800 maximum", str(ctx.exception))
        [o2] = mf.load(mf.scope(m2))
        self.assertFalse(o2.ok)
        self.assertTrue(o2.overflow)
        self.assertEqual((o2.error_prompt_tokens, o2.error_n_ctx), (900, 800))

    def test_timeout_passes_timed_out_outcome_to_parser_and_records_ok_false(self):
        slow = _make_script(
            self.base / "slow",
            "import sys, time\nsys.stderr.write('429 Too Many Requests\\n')\nsys.stderr.flush()\ntime.sleep(30)\n",
        )
        for runtime, parser_name in (("claude-code", "from_claude"), ("codex-cli", "from_codex"), ("agy-cli", "from_agy")):
            with self.subTest(runtime=runtime):
                m = self._model(f"slow-{runtime}", runtime, slow)
                seen: list[mf.Outcome] = []
                orig = getattr(mf, parser_name)

                def spy(scope, model_id, outcome, stdout, *, at, concurrent=0, _orig=orig):
                    seen.append(outcome)
                    return _orig(scope, model_id, outcome, stdout, at=at, concurrent=concurrent)

                with mock.patch.object(mf, parser_name, side_effect=spy):
                    with self.assertRaises(runtimes.AgentError) as ctx:
                        runtimes.call(m, self._req(f"to-{runtime}", timeout_s=1))
                self.assertEqual(ctx.exception.kind, "timeout")
                self.assertEqual(len(seen), 1)
                self.assertTrue(seen[0].timed_out)
                self.assertIsNone(seen[0].exit_code)
                self.assertGreater(seen[0].elapsed_s, 0.0)
                [obs] = mf.load(mf.scope(m))
                self.assertFalse(obs.ok)
                self.assertTrue(obs.rate_limited)

    def test_timeout_passes_the_result_emitted_before_it_to_the_parser(self):
        # The timeout path hands the parser the result line read before the timeout (not just the outcome):
        # a result with usage emitted before the hang reaches from_claude, and its tokens are recorded.
        slow = _make_script(
            self.base / "slow-result",
            "import json, time\n"
            "print(json.dumps({'type': 'result', 'is_error': False, 'result': 'so-far', "
            "'usage': {'input_tokens': 7, 'output_tokens': 8}}), flush=True)\n"
            "time.sleep(30)\n",
        )
        m = self._model("slow-result", "claude-code", slow)
        seen: list[str] = []
        orig = mf.from_claude

        def spy(scope, model_id, outcome, stdout, *, at, concurrent=0, _orig=orig):
            seen.append(stdout)
            return _orig(scope, model_id, outcome, stdout, at=at, concurrent=concurrent)

        with mock.patch.object(mf, "from_claude", side_effect=spy):
            with self.assertRaises(runtimes.AgentError) as ctx:
                runtimes.call(m, self._req("to-result", timeout_s=1))
        self.assertEqual(ctx.exception.kind, "timeout")
        self.assertEqual(len(seen), 1)
        self.assertIn('"result": "so-far"', seen[0])
        self.assertIn('"input_tokens": 7', seen[0])
        [obs] = mf.load(mf.scope(m))
        self.assertFalse(obs.ok)
        self.assertEqual((obs.input_tokens, obs.output_tokens), (7, 8))

    def test_a_non_missing_popen_failure_records_nothing_and_releases_the_slot(self):
        # A Popen failure other than a missing binary (the file exists but is not executable, so Popen
        # raises PermissionError) must still end the call's measurement: no observation is recorded and the
        # in-flight slot is released, so the next call to the scope sees no concurrency.
        noexec = self.base / "noexec"
        noexec.write_text("import sys\n")
        noexec.chmod(0o644)
        m = self._model("noexec", "claude-code", noexec)
        with self.assertRaises(OSError):  # PermissionError, not FileNotFoundError
            runtimes.call(m, self._req("noexec"))
        self.assertEqual(mf.load(mf.scope(m)), [])
        # a call to the same scope now runs alone: the slot the failed call held was released
        ok = _make_script(self.base / "noexec-ok",
                          "import json\nprint(json.dumps({'type': 'result', 'is_error': False, 'result': 'ok', "
                          "'usage': {'input_tokens': 1, 'output_tokens': 2}}), flush=True)\n")
        m2 = self._model("noexec", "claude-code", ok)
        self.assertEqual(runtimes.call(m2, self._req("noexec-ok")).text, "ok")
        [obs] = mf.load(mf.scope(m2))
        self.assertEqual(obs.concurrent, 0)

    def test_prestart_failures_record_nothing(self):
        models = [
            self._model("missing", "claude-code", str(self.base / "does-not-exist")),
            self._model("noport", "claude-code", "claude", endpoint="http://127.0.0.1:8081", proxy_port=0),
            self._model("agyid", "agy-cli", "agy", model_id="some-id"),
            self._model("unk", "bogus-rt", "bogus"),
        ]
        for m in models:
            with self.subTest(model=m.name):
                with self.assertRaises(runtimes.AgentError) as ctx:
                    runtimes.call(m, self._req(m.name))
                self.assertEqual(ctx.exception.kind, "unavailable")

        m_proxy = self._model("badproxy", "claude-code", "claude", endpoint="http://127.0.0.1:8081", proxy_port=18899)
        with mock.patch.object(runtimes, "ensure_proxy", side_effect=runtimes.AgentError("did not start", "unavailable")):
            with self.assertRaises(runtimes.AgentError) as ctx:
                runtimes.call(m_proxy, self._req("badproxy"))
        self.assertEqual(ctx.exception.kind, "unavailable")
        self.assertEqual(list(self.facts.iterdir()), [])
        self.assertEqual(mf.scopes(), [])

    def test_lock_held_by_another_process_bounds_wait_and_reports_measured_wait(self):
        fake = _make_script(self.base / "claude-fast", "import json\nprint(json.dumps({'type': 'result', 'is_error': False, 'result': 'ok'}))\n")
        m = self._model("mc-lock", "claude-code", fake)
        lock_file = mf._file(mf.scope(m))
        with subprocess.Popen(
            [sys.executable, "-c",
             f"import fcntl, time\nf = open({str(lock_file)!r}, 'ab+')\n"
             "fcntl.flock(f, fcntl.LOCK_EX)\nprint('locked', flush=True)\ntime.sleep(60)\n"],
            stdout=subprocess.PIPE, text=True,
        ) as holder:
            try:
                assert holder.stdout is not None
                self.assertEqual(holder.stdout.readline().strip(), "locked")
                err = io.StringIO()
                t0 = time.monotonic()
                with contextlib.redirect_stderr(err):
                    reply = runtimes.call(m, self._req("locked"))
                elapsed = time.monotonic() - t0
            finally:
                holder.terminate()
                holder.wait(timeout=10)
        self.assertEqual(reply.text, "ok")
        self.assertGreaterEqual(elapsed, mf.FACTS_LOCK_WAIT_S * 0.8)
        self.assertLess(elapsed, mf.FACTS_LOCK_WAIT_S + 2.0)
        self.assertIn(str(lock_file), err.getvalue())
        self.assertRegex(err.getvalue(), r"\d+\.\d+s")

    def test_lock_held_by_another_thread_bounds_wait_and_warns_once(self):
        fake = _make_script(self.base / "claude-fast-t", "import json\nprint(json.dumps({'type': 'result', 'is_error': False, 'result': 'ok'}))\n")
        m = self._model("mc-tlock", "claude-code", fake)
        lock_file = mf._file(mf.scope(m))
        locked, release = threading.Event(), threading.Event()

        def hold():
            with lock_file.open("ab+") as f:
                fcntl.flock(f, fcntl.LOCK_EX)
                locked.set()
                release.wait(timeout=10)
                fcntl.flock(f, fcntl.LOCK_UN)

        t = threading.Thread(target=hold)
        t.start()
        try:
            self.assertTrue(locked.wait(timeout=5))
            err = io.StringIO()
            with mock.patch.object(mf, "FACTS_LOCK_WAIT_S", 0.2), mock.patch.object(mf, "FACTS_LOCK_RETRY_S", 0.05), \
                    contextlib.redirect_stderr(err):
                t0 = time.monotonic()
                reply = runtimes.call(m, self._req("tlocked"))
                elapsed = time.monotonic() - t0
                reply2 = runtimes.call(m, self._req("tlocked2"))
        finally:
            release.set()
            t.join(timeout=5)
        self.assertEqual((reply.text, reply2.text), ("ok", "ok"))
        self.assertLess(elapsed, 1.5)
        self.assertEqual(len(err.getvalue().strip().splitlines()), 1)

    def test_unwritable_facts_dir_does_not_change_reply(self):
        fake = _make_script(self.base / "claude-ro", "import json\nprint(json.dumps({'type': 'result', 'is_error': False, 'result': 'still-ok'}))\n")
        ro_dir = self.base / "ro-facts"
        ro_dir.mkdir()
        ro_dir.chmod(stat.S_IRUSR | stat.S_IXUSR)
        self.addCleanup(lambda: ro_dir.chmod(0o700))
        m = self._model("mc-ro", "claude-code", fake)
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": str(ro_dir)}), contextlib.redirect_stderr(err):
            reply = runtimes.call(m, self._req("ro"))
        self.assertEqual(reply.text, "still-ok")
        self.assertTrue(err.getvalue())

    def test_concurrent_calls_to_one_scope_record_in_flight_count(self):
        started1, started2, go = self.base / "s1", self.base / "s2", self.base / "go"
        fake = _make_script(
            self.base / "claude-conc",
            "import json, sys, time; from pathlib import Path\nprompt = sys.stdin.read()\n"
            f"(Path({str(started1)!r}) if 'one' in prompt else Path({str(started2)!r})).write_text('1')\n"
            f"deadline = time.monotonic() + 10\nwhile not Path({str(go)!r}).exists() and time.monotonic() < deadline:\n"
            "    time.sleep(0.02)\nprint(json.dumps({'type': 'result', 'is_error': False, 'result': prompt.strip()}))\n",
        )
        m = self._model("mc-conc", "claude-code", fake)
        replies, errors = [], []

        def run_one(label: str):
            try:
                replies.append(runtimes.call(m, runtimes.Request(label, self.base, self.base / f"{label}.log")))
            except Exception as e:
                errors.append(e)

        t1 = threading.Thread(target=run_one, args=("one",))
        t1.start()
        deadline = time.monotonic() + 10
        while not started1.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(started1.exists())

        t2 = threading.Thread(target=run_one, args=("two",))
        t2.start()
        deadline = time.monotonic() + 10
        while not started2.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(started2.exists())

        go.write_text("go")
        t1.join(timeout=10)
        t2.join(timeout=10)
        self.assertEqual((errors, len(replies)), ([], 2))
        self.assertEqual(sorted(r.concurrent for r in mf.load(mf.scope(m))), [0, 1])

    def _blocked_writer(self, drain_s: float = 3.0) -> threading.Event:
        """Every stream write blocks until the returned event is set (at the end of the test); _DRAIN_S is
        clearly above a fake child's run time."""
        release = threading.Event()
        real_write = runtimes._stream_write

        def blocked(f, data):
            release.wait(60)
            real_write(f, data)

        for patch in (mock.patch.object(runtimes, "_stream_write", blocked),
                      mock.patch.object(runtimes, "_DRAIN_S", drain_s)):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(release.set)
        return release

    def _watch_done(self, prompt: str) -> threading.Event:
        """An event set once the call with `prompt` has called its done callback (it then drains its writer)."""
        seen = threading.Event()
        real_exec = runtimes._exec

        def wrapped(cmd, req, env, argv_prompt=None, *, who="", done=None):
            def d():
                done()
                if req.prompt == prompt:
                    seen.set()
            return real_exec(cmd, req, env, argv_prompt, who=who, done=d)

        patch = mock.patch.object(runtimes, "_exec", wrapped)
        patch.start()
        self.addCleanup(patch.stop)
        return seen

    def _quick_claude(self) -> Path:
        return _make_script(self.base / "claude-quick", "import json, sys\nsys.stdin.read()\n"
                            "print(json.dumps({'type': 'result', 'is_error': False, 'result': 'quick'}))\n")

    def test_elapsed_excludes_the_stream_writer_drain(self):  # G14
        self._blocked_writer()
        m = self._model("mc-drain", "claude-code", self._quick_claude())
        start = time.monotonic()
        self.assertEqual(runtimes.call(m, self._req("drain")).text, "quick")
        took = time.monotonic() - start
        [obs] = mf.load(mf.scope(m))
        self.assertGreaterEqual(took, runtimes._DRAIN_S - 0.1)  # the call itself waited for its blocked writer
        self.assertLess(obs.elapsed_s, runtimes._DRAIN_S)
        self.assertLess(obs.elapsed_s, took - 1.0)

    def _first_call_draining(self, model_a: Model) -> tuple[threading.Thread, list]:
        """Starts call A ("first") in a thread and returns once A has called done and drains its writer."""
        a_done = self._watch_done("first")
        results: list = []

        def run_a():
            try:
                results.append(runtimes.call(model_a, runtimes.Request("first", self.base, self.base / "a.log")))
            except Exception as e:
                results.append(e)

        t = threading.Thread(target=run_a)
        t.start()
        self.assertTrue(a_done.wait(20))
        self.assertTrue(t.is_alive())  # A is in its writer join
        return t, results

    def test_a_call_draining_its_writer_is_not_concurrent(self):  # G14
        release = self._blocked_writer()
        m = self._model("mc-pair", "claude-code", self._quick_claude())
        t, results = self._first_call_draining(m)
        self.assertEqual(runtimes.call(m, runtimes.Request("second", self.base, self.base / "b.log")).text, "quick")
        release.set()
        t.join(20)
        self.assertEqual([r.text for r in results], ["quick"])
        self.assertEqual([o.concurrent for o in mf.load(mf.scope(m))], [0, 0])

    def test_a_failed_spawn_draining_its_writer_is_not_concurrent(self):  # G15
        release = self._blocked_writer()
        missing = self._model("mc-spawn", "claude-code", self.base / "no-such-cli")
        valid = self._model("mc-spawn", "claude-code", self._quick_claude())
        self.assertEqual(mf.scope(missing), mf.scope(valid))
        t, results = self._first_call_draining(missing)
        self.assertEqual(runtimes.call(valid, runtimes.Request("second", self.base, self.base / "b.log")).text,
                         "quick")
        release.set()
        t.join(20)
        [err] = results
        self.assertIsInstance(err, runtimes.AgentError)
        self.assertEqual(err.kind, "unavailable")
        [obs] = mf.load(mf.scope(valid))  # none for A
        self.assertEqual(obs.concurrent, 0)

    def test_pane_path_records_success_timeout_and_skips_unopened_pane(self):
        cfg, wt = self.base / "cfg", self.base / "wt" / "task"
        cfg.mkdir()
        wt.mkdir(parents=True)
        (cfg / ".claude.json").write_text(json.dumps({"projects": {str(self.base / "wt"): {"hasTrustDialogAccepted": True}}}))
        m = Model(name="m-pane", runtime="claude-code", family="f", command_name="claude", config_dir_value=str(cfg))
        transcript = self.base / "transcript.jsonl"
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() + 5)) + ".000Z"
        transcript.write_text(json.dumps({
            "timestamp": now_iso,
            "message": {"role": "assistant", "id": "msg1", "usage": {"input_tokens": 120, "output_tokens": 35}},
        }) + "\n")
        host = panes.Host(open=lambda argv, cwd: "block:p", alive=lambda b: True)
        req = runtimes.Request("Do it.", wt, self.base / "logs" / "p1.txt", access="edit", pane=host)

        with mock.patch.object(panes, "run", return_value={
                "session_id": "sp1", "transcript_path": str(transcript), "last_assistant_message": "done"}):
            reply = runtimes.claude_code(m, req)
        self.assertEqual((reply.session_id, reply.text), ("sp1", "done"))
        [ok_rec] = mf.load(mf.scope(m))
        self.assertTrue(ok_rec.ok)
        self.assertEqual((ok_rec.input_tokens, ok_rec.output_tokens), (120, 35))

        with mock.patch.object(panes, "run", side_effect=TimeoutError("too slow")):
            with self.assertRaises(runtimes.AgentError) as ctx:
                runtimes.claude_code(m, req)
        self.assertEqual(ctx.exception.kind, "timeout")
        recs = mf.load(mf.scope(m))
        self.assertEqual((len(recs), recs[1].ok), (2, False))

        unopened = runtimes.Request("Do it.", wt, self.base / "logs" / "p2.txt", access="edit",
                                    pane=panes.Host(open=lambda argv, cwd: None, alive=lambda b: True))
        with self.assertRaises(runtimes.AgentError):
            runtimes.claude_code(m, unopened)
        self.assertEqual(len(mf.load(mf.scope(m))), 2)

    def test_headless_log_write_failure_still_records_ok_false(self):
        fake = _make_script(
            self.base / "claude-logfail",
            "import json\nprint(json.dumps({'type': 'result', 'is_error': False, 'result': 'ok', "
            "'usage': {'input_tokens': 7, 'output_tokens': 9}}))\n",
        )
        m = self._model("mc-logfail", "claude-code", fake)
        ro_logs = self.base / "ro-logs"
        ro_logs.mkdir()
        ro_logs.chmod(stat.S_IRUSR | stat.S_IXUSR)
        self.addCleanup(lambda: ro_logs.chmod(0o700))
        req = runtimes.Request("Do it.", self.base, ro_logs / "call.log")
        with self.assertRaises(PermissionError):
            runtimes.call(m, req)
        [obs] = mf.load(mf.scope(m))
        self.assertFalse(obs.ok)
        self.assertEqual((obs.input_tokens, obs.output_tokens), (7, 9))

    def test_pane_cleanup_failure_after_open_records_ok_false(self):
        cfg, wt, logs_dir = self.base / "cfg2", self.base / "wt2" / "task", self.base / "pane-logs"
        cfg.mkdir()
        wt.mkdir(parents=True)
        logs_dir.mkdir()
        self.addCleanup(lambda: logs_dir.chmod(0o700))
        (cfg / ".claude.json").write_text(json.dumps({"projects": {str(self.base / "wt2"): {"hasTrustDialogAccepted": True}}}))
        m = Model(name="m-pane-cleanup", runtime="claude-code", family="f", command_name="claude", config_dir_value=str(cfg))
        done = logs_dir / "p1.stop.json"

        def open_then_lock_dir(argv, cwd):
            done.write_text(json.dumps({"session_id": "s1", "transcript_path": "/nonexistent", "last_assistant_message": "ok"}))
            logs_dir.chmod(stat.S_IRUSR | stat.S_IXUSR)  # real PermissionError when panes.run unlinks spawn.json in finally
            return "block:p"

        req = runtimes.Request("Do it.", wt, logs_dir / "p1.txt", access="edit",
                               pane=panes.Host(open=open_then_lock_dir, alive=lambda b: True))
        with self.assertRaises(PermissionError):
            runtimes.claude_code(m, req)
        [obs] = mf.load(mf.scope(m))
        self.assertFalse(obs.ok)
        self.assertGreater(obs.elapsed_s, 0.0)

        logs_dir.chmod(0o700)
        req2 = runtimes.Request("Do it.", wt, logs_dir / "p2.txt", access="edit",
                                pane=panes.Host(open=lambda argv, cwd: "block:p2", alive=lambda b: True))
        with mock.patch("os.open", side_effect=PermissionError("no spawn")):
            with self.assertRaises(PermissionError):
                runtimes.claude_code(m, req2)
        self.assertEqual(len(mf.load(mf.scope(m))), 1)  # failed before host.open: no second record

    def test_scopes_lists_scope_whose_model_is_no_longer_in_registry(self):
        sc = mf.scope(Model(name="retired-model", runtime="codex-cli", family="f"))
        mf.record(mf.Observation(
            scope=sc, at=1.0, ok=True, input_tokens=1, output_tokens=2, elapsed_s=0.5,
            stated_context_window=None, stated_max_output_tokens=None, overflow=False,
            error_n_ctx=None, error_prompt_tokens=None, rate_limited=False, concurrent=0,
        ))
        reg_file = self.base / "models.json"
        reg_file.write_text(json.dumps({"models": {}}))
        with mock.patch.dict(os.environ, {"AGEHA_REGISTRY": str(reg_file),
                                          "AGEHA_MODELS_OVERLAY": str(self.base / "no-overlay.json")}):
            self.assertEqual(registry.load(), {})
            self.assertEqual(mf.scopes(), [sc])


if __name__ == "__main__":
    unittest.main()
