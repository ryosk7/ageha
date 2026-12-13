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
from agentkit import admission, panes, registry, runtimes  # noqa: E402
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
        m = self._model("mc-conc", "claude-code", fake, concurrency=2)  # both are admitted at once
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


_RATE_LIMITED = "import sys\nsys.stderr.write('429 Too Many Requests\\n')\nsys.exit(1)\n"
_OK = "import json\nprint(json.dumps({'type': 'result', 'is_error': False, 'session_id': 's', 'result': 'ok'}))\n"

_G1_WORKER = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from agentkit import runtimes
from agentkit.registry import Model
m = Model(name="g1", runtime="claude-code", family="f", command_name=sys.argv[2], concurrency=1)
base = Path(sys.argv[3])
print(runtimes.call(m, runtimes.Request(sys.argv[4], base, base / (sys.argv[4] + ".log"))).text)
"""


class AdmittedCallTest(unittest.TestCase):
    """Every runtime call takes an admission slot of its scope (agentkit/admission.py)."""

    setUp = RuntimeFactsTest.setUp  # the same temp facts dir and warning reset
    _req = RuntimeFactsTest._req
    _model = RuntimeFactsTest._model

    def _audit(self, scope: str) -> list[dict]:
        path = admission._dir() / f"{admission._digest(scope)}.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line]

    def _limit(self, scope: str) -> int:
        [row] = [r for r in admission.status() if r["scope"] == scope]
        return row["limit"]

    def _wait(self, path: Path, timeout: float = 10.0) -> None:
        deadline = time.monotonic() + timeout
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(path.exists(), path)

    def test_g1_two_processes_at_concurrency_one_run_one_after_the_other(self):
        times = self.base / "times"
        fake = _make_script(
            self.base / "claude-g1",
            "import json, sys, time\nlabel = sys.stdin.read().strip()\n"
            f"with open({str(times)!r}, 'a') as f:\n    f.write(f'{{label}} start {{time.time()}}\\n')\n"
            "time.sleep(0.5)\n"
            f"with open({str(times)!r}, 'a') as f:\n    f.write(f'{{label}} end {{time.time()}}\\n')\n"
            "print(json.dumps({'type': 'result', 'is_error': False, 'result': label}))\n")
        env = {**os.environ, "AGEHA_FACTS_DIR": str(self.facts)}
        procs = [subprocess.Popen([sys.executable, "-c", _G1_WORKER, str(HERE.parent), str(fake), str(self.base), label],
                                  env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                 for label in ("one", "two")]
        outs = [p.communicate(timeout=60) for p in procs]
        self.assertEqual([p.returncode for p in procs], [0, 0], outs)
        self.assertEqual(sorted(o[0].strip() for o in outs), ["one", "two"])
        spans: dict[str, dict[str, float]] = {}
        for line in times.read_text().splitlines():
            label, what, at = line.split()
            spans.setdefault(label, {})[what] = float(at)
        first, second = sorted(spans.values(), key=lambda s: s["start"])
        self.assertLessEqual(first["end"], second["start"])
        self.assertEqual(sorted(o.concurrent for o in mf.load(mf.scope(
            self._model("g1", "claude-code", fake)))), [0, 0])

    def test_g2_a_rate_limit_while_another_holds_a_slot_lowers_the_limit(self):
        m = self._model("g2", "claude-code", _make_script(self.base / "claude-g2", _RATE_LIMITED), concurrency=2)
        sc = mf.scope(m)
        with admission.slot(sc, 2, 5.0):
            with self.assertRaises(runtimes.AgentError) as ctx:
                runtimes.call(m, self._req("g2"))
        self.assertEqual(ctx.exception.kind, "rate_limited")
        [obs] = mf.load(sc)
        self.assertEqual((obs.rate_limited, obs.concurrent), (True, 1))
        self.assertEqual(self._limit(sc), 1)
        self.assertEqual([(a["old"], a["new"], a["reason"]) for a in self._audit(sc)],
                         [(2, 1, "overflow_under_load")])

    def test_g7_a_holder_granted_after_the_call_counts_as_load_at_report(self):
        started, go = self.base / "a-started", self.base / "a-go"
        fake = _make_script(
            self.base / "claude-g7",
            "import sys, time; from pathlib import Path\n"
            f"Path({str(started)!r}).write_text('1')\ndeadline = time.monotonic() + 10\n"
            f"while not Path({str(go)!r}).exists() and time.monotonic() < deadline:\n    time.sleep(0.02)\n"
            "sys.stderr.write('429 Too Many Requests\\n')\nsys.exit(1)\n")
        m = self._model("g7", "claude-code", fake, concurrency=2)
        sc = mf.scope(m)
        errors: list[BaseException] = []

        def run_a():
            try:
                runtimes.call(m, self._req("g7a"))
            except BaseException as e:
                errors.append(e)

        a = threading.Thread(target=run_a)
        a.start()
        self._wait(started)
        with admission.slot(sc, 2, 5.0) as b:  # B is granted while A's CLI runs, and holds until A returned
            self.assertEqual(b.others, 1)
            go.write_text("go")
            a.join(20)
            self.assertFalse(a.is_alive())
            limit_while_b_holds = self._limit(sc)  # A reported while B still held its slot
        [err] = errors
        self.assertEqual(err.kind, "rate_limited")
        [obs] = mf.load(sc)
        self.assertEqual(obs.concurrent, 0)  # A was granted first
        self.assertEqual((limit_while_b_holds, self._limit(sc)), (1, 1))
        self.assertEqual([(a["old"], a["new"], a["reason"]) for a in self._audit(sc)],
                         [(2, 1, "overflow_under_load")])

    def test_g7_a_rate_limit_of_the_only_holder_leaves_the_limit(self):
        m = self._model("g7-alone", "claude-code", _make_script(self.base / "claude-g7-alone", _RATE_LIMITED),
                        concurrency=2)
        sc = mf.scope(m)
        with self.assertRaises(runtimes.AgentError) as ctx:
            runtimes.call(m, self._req("g7-alone"))
        self.assertEqual(ctx.exception.kind, "rate_limited")
        self.assertEqual(self._limit(sc), 2)
        self.assertEqual(self._audit(sc), [])

    def test_g3_a_wait_past_the_timeout_is_a_timeout_and_starts_no_cli(self):
        marker = self.base / "g3-started"
        fake = _make_script(self.base / "claude-g3", f"from pathlib import Path\nPath({str(marker)!r}).write_text('1')\n")
        m = self._model("g3", "claude-code", fake)
        with admission.slot(mf.scope(m), 1, 5.0):
            t0 = time.monotonic()
            with self.assertRaises(runtimes.AgentError) as ctx:
                runtimes.call(m, self._req("g3", timeout_s=1))
            waited = time.monotonic() - t0
        self.assertEqual(ctx.exception.kind, "timeout")
        self.assertIn("admission timeout", str(ctx.exception))
        self.assertIsInstance(ctx.exception.__cause__, admission.Timeout)
        self.assertLess(waited, 5.0)
        self.assertFalse(marker.exists())
        self.assertEqual(mf.load(mf.scope(m)), [])

    def test_g8_a_state_lock_held_past_the_timeout_is_a_timeout_and_starts_no_cli(self):
        marker = self.base / "g8-started"
        fake = _make_script(self.base / "claude-g8", f"from pathlib import Path\nPath({str(marker)!r}).write_text('1')\n")
        m = self._model("g8", "claude-code", fake)
        d = admission._dir()
        d.mkdir(parents=True)
        lock_file = d / f"{admission._digest(mf.scope(m))}.lock"
        with subprocess.Popen(
            [sys.executable, "-c",
             f"import fcntl, time\nf = open({str(lock_file)!r}, 'ab')\n"
             "fcntl.flock(f, fcntl.LOCK_EX)\nprint('locked', flush=True)\ntime.sleep(60)\n"],
            stdout=subprocess.PIPE, text=True,
        ) as holder:
            try:
                assert holder.stdout is not None
                self.assertEqual(holder.stdout.readline().strip(), "locked")
                with self.assertRaises(runtimes.AgentError) as ctx:
                    runtimes.call(m, self._req("g8", timeout_s=1))
            finally:
                holder.terminate()
                holder.wait(timeout=10)
        self.assertEqual(ctx.exception.kind, "timeout")
        self.assertFalse(marker.exists())
        self.assertEqual(mf.load(mf.scope(m)), [])

    def test_g8_a_failing_report_keeps_the_reply_and_warns_once(self):
        fake = _make_script(self.base / "claude-g8r", _OK)
        m = self._model("g8r", "claude-code", fake)
        baseline = runtimes.call(m, self._req("g8r"))
        for failure in (admission.Timeout("admission timeout for x: state lock busy"), OSError("disk gone")):
            with self.subTest(failure=type(failure).__name__):
                err = io.StringIO()
                with mock.patch.object(runtimes, "_RECORD_WARNED", False), \
                        mock.patch.object(admission, "report", side_effect=failure) as report, \
                        contextlib.redirect_stderr(err):
                    reply = runtimes.call(m, self._req("g8r"))
                self.assertEqual(reply, baseline)
                report.assert_called_once()
                self.assertEqual(len(err.getvalue().strip().splitlines()), 1, err.getvalue())
                self.assertIn(str(failure), err.getvalue())
                self.assertEqual(admission.holders(mf.scope(m)), 0)  # the slot was still released

    def test_a_failing_release_never_replaces_the_calls_error(self):
        m = self._model("rel", "claude-code", _make_script(self.base / "claude-rel", _RATE_LIMITED))
        err = io.StringIO()
        real_release = admission._release_hold

        def release_then_fail(*args):
            real_release(*args)  # the hold is really released; only the error is injected
            raise OSError("release failed")

        with mock.patch.object(admission, "_release_hold", side_effect=release_then_fail), \
                contextlib.redirect_stderr(err):
            with self.assertRaises(runtimes.AgentError) as ctx:
                runtimes.call(m, self._req("rel"))
        self.assertEqual(ctx.exception.kind, "rate_limited")
        self.assertIn("release failed", err.getvalue())

    def test_g4_an_unwritable_facts_dir_runs_the_call_with_one_warning(self):
        fake = _make_script(self.base / "claude-g4", _OK)
        ro_dir = self.base / "ro-facts-g4"
        ro_dir.mkdir()
        ro_dir.chmod(stat.S_IRUSR | stat.S_IXUSR)
        self.addCleanup(lambda: ro_dir.chmod(0o700))
        m = self._model("g4", "claude-code", fake)
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": str(ro_dir)}), contextlib.redirect_stderr(err):
            reply = runtimes.call(m, self._req("g4"))
        self.assertEqual(reply.text, "ok")
        self.assertEqual(len(err.getvalue().strip().splitlines()), 1, err.getvalue())

    def test_a_failed_acquisition_runs_without_a_slot(self):
        fake = _make_script(self.base / "claude-noslot", _RATE_LIMITED)
        m = self._model("noslot", "claude-code", fake)
        err = io.StringIO()
        with mock.patch.object(admission, "slot", side_effect=OSError("no admission dir")), \
                mock.patch.object(admission, "holders") as holders, \
                mock.patch.object(admission, "report") as report, contextlib.redirect_stderr(err):
            with self.assertRaises(runtimes.AgentError) as ctx:
                runtimes.call(m, self._req("noslot"))
        self.assertEqual(ctx.exception.kind, "rate_limited")
        [obs] = mf.load(mf.scope(m))
        self.assertEqual((obs.rate_limited, obs.concurrent), (True, 0))
        holders.assert_not_called()
        report.assert_not_called()
        self.assertIn("no admission dir", err.getvalue())

    def test_holders_is_counted_only_for_an_overflow_or_rate_limit_granted_alone(self):
        ok_m = self._model("h-ok", "claude-code", _make_script(self.base / "claude-h-ok", _OK))
        rl_m = self._model("h-rl", "claude-code", _make_script(self.base / "claude-h-rl", _RATE_LIMITED),
                           concurrency=2)
        with mock.patch.object(admission, "holders", wraps=admission.holders) as holders:
            runtimes.call(ok_m, self._req("h-ok"))
            holders.assert_not_called()
            with admission.slot(mf.scope(rl_m), 2, 5.0), self.assertRaises(runtimes.AgentError):
                runtimes.call(rl_m, self._req("h-rl1"))  # granted with others == 1
            holders.assert_not_called()
            with self.assertRaises(runtimes.AgentError):
                runtimes.call(rl_m, self._req("h-rl2"))  # granted alone
            holders.assert_called_once_with(mf.scope(rl_m))

    def test_the_cli_holds_the_slot_descriptor(self):
        fds_file = self.base / "fds"
        fake = _make_script(
            self.base / "claude-fds",
            "import json, os\nlinks = {}\nfor n in os.listdir('/proc/self/fd'):\n    try:\n"
            "        links[n] = os.readlink(f'/proc/self/fd/{n}')\n    except OSError:\n        pass\n"
            f"open({str(fds_file)!r}, 'w').write(json.dumps(links))\n"
            "print(json.dumps({'type': 'result', 'is_error': False, 'result': 'ok'}))\n")
        m = self._model("fds", "claude-code", fake)
        grants: list = []
        real = admission.child_kwargs

        def spy(grant):
            grants.append(grant)
            return real(grant)

        with mock.patch.object(admission, "child_kwargs", side_effect=spy):
            runtimes.call(m, self._req("fds"))
        [grant] = grants
        links = json.loads(fds_file.read_text())
        hold_prefix = str(admission._dir() / f"{admission._digest(mf.scope(m))}.hold.")
        self.assertTrue(links.get(str(grant.hold_fd), "").startswith(hold_prefix), links)

    def test_a_cli_found_only_from_the_calls_cwd_still_waits_for_its_slot(self):
        for work_name in ("work", "work:colon"):  # a colon in the cwd is no PATH separator
            with self.subTest(cwd=work_name):
                self._relative_cli_waits(self.base / work_name)

    def _relative_cli_waits(self, work: Path) -> None:
        (work / "bin").mkdir(parents=True)
        marker = self.base / "rel-started"
        body = f"from pathlib import Path\nPath({str(marker)!r}).write_text('1')\n"
        _make_script(work / "rel-cli", body)
        _make_script(work / "bin" / "rel-on-path", body)
        # the executable override names a relative path, or a bare name on a relative PATH entry
        cases = [("./rel-cli", {}), ("rel-on-path", {"PATH": "bin"})]
        for command, env in cases:
            with self.subTest(command=command):
                m = self._model(f"rel-{command}", "claude-code", "unused", command_env="AGEHA_TEST_REL_CLI")
                self.assertFalse((Path.cwd() / command).exists())  # not found from this process's cwd
                with admission.slot(mf.scope(m), 1, 5.0), \
                        mock.patch.dict(os.environ, {"AGEHA_TEST_REL_CLI": command, **env}):
                    self.assertEqual(m.command(), command)
                    with self.assertRaises(runtimes.AgentError) as ctx:
                        runtimes.call(m, runtimes.Request("Do it.", work, self.base / "rel.log", timeout_s=1))
                self.assertEqual(ctx.exception.kind, "timeout")
                self.assertFalse(marker.exists())

    def test_a_cli_that_is_not_installed_takes_no_slot(self):
        m = self._model("absent", "claude-code", self.base / "no-such-cli")
        with mock.patch.object(admission, "slot") as slot:
            with self.assertRaises(runtimes.AgentError) as ctx:
                runtimes.call(m, self._req("absent"))
        self.assertEqual(ctx.exception.kind, "unavailable")
        slot.assert_not_called()
        self.assertFalse(admission._dir().exists())

    def _pane(self, name: str, opener=lambda argv, cwd: "block:p"):
        cfg, wt = self.base / f"cfg-{name}", self.base / f"wt-{name}" / "task"
        cfg.mkdir()
        wt.mkdir(parents=True)
        (cfg / ".claude.json").write_text(json.dumps({"projects": {str(wt.parent): {"hasTrustDialogAccepted": True}}}))
        m = Model(name=name, runtime="claude-code", family="f", command_name="claude", config_dir_value=str(cfg),
                  concurrency=2)
        opened: list = []

        def open_(argv, cwd):
            opened.append(argv)
            return opener(argv, cwd)

        req = runtimes.Request("Do it.", wt, self.base / "logs" / f"{name}.txt", access="edit",
                               pane=panes.Host(open=open_, alive=lambda b: True), timeout_s=1)
        return m, req, opened

    def test_the_pane_takes_a_slot_and_reports_when_handed(self):
        m, req, _ = self._pane("pane-ok")
        sc = mf.scope(m)
        with admission.slot(sc, 2, 5.0), \
                mock.patch.object(panes, "run", return_value={"session_id": "s", "last_assistant_message": "done"}), \
                mock.patch.object(admission, "report", wraps=admission.report) as report:
            self.assertEqual(runtimes.claude_code(m, req).text, "done")
            self.assertEqual(admission.holders(sc), 1)  # the pane's slot is released
        report.assert_called_once_with(sc, overflowed_under_load=False, ok=True)
        [obs] = mf.load(sc)
        self.assertEqual(obs.concurrent, 1)

        unopened, req2, _ = self._pane("pane-none", opener=lambda argv, cwd: None)
        with mock.patch.object(admission, "report") as report:
            with self.assertRaises(runtimes.AgentError):
                runtimes.claude_code(unopened, req2)
        report.assert_not_called()

    def test_a_pane_that_waits_past_its_timeout_opens_no_pane(self):
        m, req, opened = self._pane("pane-wait")
        sc = mf.scope(m)
        with admission.slot(sc, 2, 5.0), admission.slot(sc, 2, 5.0):
            with self.assertRaises(runtimes.AgentError) as ctx:
                runtimes.claude_code(m, req)
        self.assertEqual(ctx.exception.kind, "timeout")
        self.assertEqual(opened, [])
        self.assertEqual(mf.load(sc), [])


if __name__ == "__main__":
    unittest.main()
