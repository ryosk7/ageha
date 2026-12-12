"""agentkit/modelfacts.py: what each call reports, kept per scope (observation only)."""

import fcntl
import json
import multiprocessing
import os
import sys
import tempfile
import threading
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from agentkit import modelfacts as mf  # noqa: E402
from agentkit.registry import Model  # noqa: E402


def _obs(scope="s", at=1.0, **kw):
    d = dict(scope=scope, at=at, ok=True, input_tokens=None, output_tokens=None, elapsed_s=1.0,
             stated_context_window=None, stated_max_output_tokens=None, overflow=False,
             error_n_ctx=None, error_prompt_tokens=None, rate_limited=False, concurrent=0)
    d.update(kw)
    return mf.Observation(**d)


def _outcome(exit_code=0, timed_out=False, elapsed_s=2.0, stderr=""):
    return mf.Outcome(exit_code=exit_code, timed_out=timed_out, elapsed_s=elapsed_s, stderr=stderr)


WRITER_WAIT_S = 120  # how long the test waits for each writer process


def _worker(facts_dir: str, scope: str, base_at: float) -> None:
    """G4: one of several processes appending to one scope. Module level so it pickles under any start
    method; AGEHA_FACTS_DIR is set inside so the real state dir is never touched. record() runs with the
    production lock wait and retry pause."""
    os.environ["AGEHA_FACTS_DIR"] = facts_dir
    for i in range(200):
        mf.record(_obs(scope, base_at + i))


class FromClaudeTest(unittest.TestCase):
    OK = json.dumps({"type": "result", "is_error": False,
                     "usage": {"input_tokens": 10, "output_tokens": 40},
                     "modelUsage": {"m": {"contextWindow": 100000, "maxOutputTokens": 32000}}})

    def test_ok_with_stated_limits_on_exact_model_id(self):
        o = mf.from_claude("s", "m", _outcome(), self.OK, at=1.0)
        self.assertTrue(o.ok)
        self.assertEqual((o.input_tokens, o.output_tokens), (10, 40))
        self.assertEqual((o.stated_context_window, o.stated_max_output_tokens), (100000, 32000))
        self.assertFalse(o.overflow)
        self.assertFalse(o.rate_limited)

    def test_stated_limits_need_an_exact_model_id(self):
        for model_id in ("other", ""):  # G3: no match, no attribution
            o = mf.from_claude("s", model_id, _outcome(), self.OK, at=1.0)
            self.assertTrue(o.ok)
            self.assertIsNone(o.stated_context_window)
            self.assertIsNone(o.stated_max_output_tokens)

    def test_error_result_reports_overflow(self):
        stdout = json.dumps({"type": "result", "is_error": True,
                             "result": 'API Error: 400 {"error": {"code": 400, '
                                       '"type": "exceed_context_size_error", "n_prompt_tokens": 120000, '
                                       '"n_ctx": 104448}}'})
        o = mf.from_claude("s", "m", _outcome(), stdout, at=1.0)
        self.assertFalse(o.ok)
        self.assertTrue(o.overflow)
        self.assertEqual((o.error_n_ctx, o.error_prompt_tokens), (104448, 120000))

    def test_exit_zero_with_absent_report_is_not_ok(self):  # G2
        self.assertFalse(mf.from_claude("s", "m", _outcome(), "", at=1.0).ok)

    def test_exit_one_with_overflow_in_stderr(self):
        o = mf.from_claude("s", "m", _outcome(exit_code=1, stderr="Context size has been exceeded."),
                           "", at=1.0)
        self.assertFalse(o.ok)
        self.assertTrue(o.overflow)
        self.assertIsNone(o.error_n_ctx)
        self.assertIsNone(o.error_prompt_tokens)

    def test_failed_call_states_nothing(self):  # G3: stated and error limits stay separate
        stdout = json.dumps({"type": "result", "is_error": True, "result": "boom",
                             "modelUsage": {"m": {"contextWindow": 100000, "maxOutputTokens": 32000}}})
        o = mf.from_claude("s", "m", _outcome(), stdout, at=1.0)
        self.assertFalse(o.ok)
        self.assertIsNone(o.stated_context_window)
        self.assertIsNone(o.stated_max_output_tokens)


class FromCodexTest(unittest.TestCase):
    OK = "\n".join([
        json.dumps({"type": "thread.started", "thread_id": "t1"}),
        json.dumps({"type": "turn.started"}),
        json.dumps({"type": "item.completed", "item": {"type": "message", "text": "hi"}}),
        json.dumps({"type": "turn.completed",
                    "usage": {"input_tokens": 700, "cached_input_tokens": 640,
                              "cache_write_input_tokens": 0, "output_tokens": 90,
                              "reasoning_output_tokens": 10}}),
    ])

    def test_ok_with_tokens_from_turn_completed(self):
        o = mf.from_codex("s", "x", _outcome(), self.OK, at=1.0)
        self.assertTrue(o.ok)
        self.assertEqual((o.input_tokens, o.output_tokens), (700, 90))
        self.assertIsNone(o.stated_context_window)
        self.assertIsNone(o.stated_max_output_tokens)

    def test_non_json_lines_are_skipped(self):
        o = mf.from_codex("s", "x", _outcome(), "not json\n" + self.OK + "\n[1, 2]\n", at=1.0)
        self.assertTrue(o.ok)
        self.assertEqual(o.output_tokens, 90)

    def test_turn_failed_with_too_long_prompt(self):
        stdout = "\n".join([
            json.dumps({"type": "turn.started"}),
            json.dumps({"type": "turn.failed",
                        "error": {"message": "prompt is too long: 210000 tokens > 200000 maximum"}}),
        ])
        o = mf.from_codex("s", "x", _outcome(exit_code=1), stdout, at=1.0)
        self.assertFalse(o.ok)
        self.assertTrue(o.overflow)
        self.assertEqual((o.error_prompt_tokens, o.error_n_ctx), (210000, 200000))

    def test_exit_zero_without_turn_completed_is_not_ok(self):  # G2
        stdout = json.dumps({"type": "thread.started", "thread_id": "t1"})
        self.assertFalse(mf.from_codex("s", "x", _outcome(), stdout, at=1.0).ok)

    def test_timed_out_is_not_ok(self):
        o = mf.from_codex("s", "x", _outcome(exit_code=None, timed_out=True), self.OK, at=1.0)
        self.assertFalse(o.ok)

    def test_line_separator_inside_an_error_message_is_one_event(self):
        # U+2028 is legal inside a JSON string and must not split the event into two unparseable halves
        message = "prompt is too long: 210000 tokens > 200000 maximum (cut\u2028off)"
        stdout = "\n".join([
            json.dumps({"type": "turn.started"}),
            # ensure_ascii=False: the separator stays raw in the JSONL, as non-escaping
            # serializers emit it; the default would hide the bug by escaping it
            json.dumps({"type": "turn.failed", "error": {"message": message}}, ensure_ascii=False),
        ])
        o = mf.from_codex("s", "x", _outcome(exit_code=1), stdout, at=1.0)
        self.assertFalse(o.ok)
        self.assertTrue(o.overflow)
        self.assertEqual((o.error_prompt_tokens, o.error_n_ctx), (210000, 200000))


class FromAgyTest(unittest.TestCase):
    def test_ok(self):
        o = mf.from_agy("s", "x", _outcome(),
                        '{"status": "SUCCESS", "usage": {"input_tokens": 5, "output_tokens": 7}}', at=1.0)
        self.assertTrue(o.ok)
        self.assertEqual((o.input_tokens, o.output_tokens), (5, 7))

    def test_missing_status_is_not_ok(self):
        self.assertFalse(mf.from_agy("s", "x", _outcome(), '{"usage": {"input_tokens": 5}}', at=1.0).ok)

    def test_error_object_reports_rate_limit(self):
        o = mf.from_agy("s", "x", _outcome(exit_code=1),
                        '{"status": "ERROR", "error": {"message": "429 Too Many Requests"}}', at=1.0)
        self.assertFalse(o.ok)
        self.assertTrue(o.rate_limited)


class ErrorFactsTest(unittest.TestCase):
    def test_llama_json_embedded(self):
        f = mf.error_facts('API Error: 400 {"error": {"code": 400, "type": "exceed_context_size_error", '
                           '"n_prompt_tokens": 120000, "n_ctx": 104448}}')
        self.assertEqual(f, {"overflow": True, "n_ctx": 104448, "prompt_tokens": 120000,
                             "rate_limited": False})

    def test_llama_json_top_level_type(self):
        f = mf.error_facts('{"type": "exceed_context_size_error", "n_prompt_tokens": 5, "n_ctx": 6}')
        self.assertEqual(f, {"overflow": True, "n_ctx": 6, "prompt_tokens": 5, "rate_limited": False})

    def test_context_size_exceeded_text(self):
        f = mf.error_facts("Context size has been exceeded.")
        self.assertEqual(f, {"overflow": True, "n_ctx": None, "prompt_tokens": None, "rate_limited": False})

    def test_prompt_too_long(self):
        f = mf.error_facts("prompt is too long: 210000 tokens > 200000 maximum")
        self.assertEqual(f, {"overflow": True, "n_ctx": 200000, "prompt_tokens": 210000,
                             "rate_limited": False})

    def test_context_length_exceeded_anywhere(self):
        f = mf.error_facts("API Error: context_length_exceeded: prompt is 200001 tokens")
        self.assertEqual(f, {"overflow": True, "n_ctx": None, "prompt_tokens": None, "rate_limited": False})

    def test_http_429_shapes(self):
        for text in ('API Error: 429 {"error": "throttled"}',
                     'Error: 429',
                     '{"code": 429}',
                     'Status: 429',
                     'HTTP/1.1 429 Too Many Requests',
                     '429 Too Many Requests',        # a line starting with 429
                     "foo\n429\nbar"):
            f = mf.error_facts(text)
            self.assertTrue(f["rate_limited"], text)
            self.assertFalse(f["overflow"], text)

    def test_rate_limit_words(self):
        for text in ("rate_limit hit", "Rate limit exceeded", "rate limit error", "Too Many Requests"):
            self.assertTrue(mf.error_facts(text)["rate_limited"], text)

    def test_unrelated_text_says_nothing(self):
        for text in ("used 1429 tokens", "id 14290", "all good"):
            self.assertEqual(mf.error_facts(text),
                             {"overflow": False, "n_ctx": None, "prompt_tokens": None,
                              "rate_limited": False}, text)


class NeverRaisesTest(unittest.TestCase):  # G1
    STDOUTS = ["null", "[]", '{"usage": "x"}', '{"modelUsage": []}',
               b"\xff\xfe\x00\x01garbage".decode("utf-8", "replace")]
    WRONG_TYPES = [None, 42, ["not", "a", "str"]]

    def test_each_parser_on_garbage_stdout(self):
        outcome = _outcome(exit_code=None, timed_out=True,
                           stderr=b"\x00\xff\xfe".decode("latin-1"))
        for stdout in self.STDOUTS + self.WRONG_TYPES:
            for parser in (mf.from_claude, mf.from_codex, mf.from_agy):
                o = parser("s", "m", outcome, stdout, at=1.0)
                self.assertIsInstance(o, mf.Observation)
                self.assertFalse(o.ok, (parser, stdout))

    def test_each_parser_on_wrong_typed_model_id(self):
        for parser in (mf.from_claude, mf.from_codex, mf.from_agy):
            for model_id in (None, 42, ["m"]):
                o = parser("s", model_id, _outcome(), '{"is_error": false}', at=1.0)
                self.assertIsInstance(o, mf.Observation)

    def test_ok_result_with_missing_or_non_object_model_usage(self):  # the ok branch, not just garbage
        usage = {"input_tokens": 1, "output_tokens": 2}
        cases = [
            {"is_error": False, "usage": usage},                     # modelUsage absent
            {"is_error": False, "usage": usage, "modelUsage": None},
            {"is_error": False, "usage": usage, "modelUsage": []},
            {"is_error": False, "usage": usage, "modelUsage": "x"},
        ]
        for d in cases:
            o = mf.from_claude("s", "m", _outcome(), json.dumps(d), at=1.0)
            self.assertTrue(o.ok, d)
            self.assertEqual((o.input_tokens, o.output_tokens), (1, 2), d)
            self.assertIsNone(o.stated_context_window, d)
            self.assertIsNone(o.stated_max_output_tokens, d)

    def test_error_facts_on_non_string(self):
        self.assertEqual(mf.error_facts(None),  # type: ignore[arg-type]
                         {"overflow": False, "n_ctx": None, "prompt_tokens": None,
                          "rate_limited": False})


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._old = os.environ.get("AGEHA_FACTS_DIR")
        os.environ["AGEHA_FACTS_DIR"] = self.tmp.name

    def tearDown(self):
        if self._old is None:
            os.environ.pop("AGEHA_FACTS_DIR", None)
        else:
            os.environ["AGEHA_FACTS_DIR"] = self._old

    def test_root_prefers_the_env_dir(self):
        self.assertEqual(mf.root(), Path(self.tmp.name))

    def test_scopes_with_any_characters_keep_separate_histories(self):  # G4
        a, b = "http://h:1#a/b", "http://h:1#a_b"
        mf.record(_obs(a, 1.0))
        mf.record(_obs(b, 2.0))
        self.assertEqual([o.at for o in mf.load(a)], [1.0])
        self.assertEqual([o.at for o in mf.load(b)], [2.0])

    def test_scope_with_unicode_line_separators_round_trips(self):
        for ch in ("\x85", "\u2028", "\u2029"):  # U+0085, U+2028, U+2029: line separators to splitlines, not "\n"
            scope = "a" + ch + "b"
            mf.record(_obs(scope, 1.0, output_tokens=7))
            self.assertEqual([r.scope for r in mf.load(scope)], [scope], ch)
            self.assertEqual([r.output_tokens for r in mf.load(scope)], [7], ch)

    def test_load_skips_a_record_missing_a_nullable_field(self):
        scope = "s"
        mf.record(_obs(scope, 1.0))
        missing = {"scope": scope, "at": 3.0, "ok": True, "elapsed_s": 1.0, "overflow": False,
                   "rate_limited": False, "concurrent": 0}  # e.g. no input_tokens
        with mf._file(scope).open("a", encoding="utf-8") as f:
            f.write(json.dumps(missing) + "\n")
        mf.record(_obs(scope, 4.0))
        self.assertEqual([o.at for o in mf.load(scope)], [1.0, 4.0])

    def test_load_drops_invalid_lines_and_survives_a_torn_line(self):
        scope = "s"
        mf.record(_obs(scope, 1.0))
        path = mf._file(scope)
        broken = json.dumps(asdict(_obs(scope, 3.0)))
        bad_scope = json.dumps(asdict(_obs("other", 2.0)))
        with path.open("a", encoding="utf-8") as f:
            f.write(bad_scope + "\n")
            f.write("42\n")                                   # a JSON scalar, not a record
            f.write(json.dumps(asdict(_obs(scope, 3.0, output_tokens="x"))) + "\n")  # wrong field type
            f.write(broken[:len(broken) // 2])                # torn: cut mid-record, no newline
        mf.record(_obs(scope, 4.0))  # closes the torn line, then appends its own
        self.assertEqual([o.at for o in mf.load(scope)], [1.0, 4.0])
        self.assertEqual([o.at for o in mf.load(scope, last=1)], [4.0])
        self.assertEqual(mf.load(scope, last=0), [])
        self.assertEqual(mf.load("never recorded"), [])

    def test_concurrent_writers_in_several_processes(self):  # G4
        scope = "conc"
        # Its own facts dir on a tmpfs: the other test modules' disk I/O in a parallel `make verify` must not slow
        # the writers' fsync. What is checked (no record lost or torn) does not depend on the file system.
        shm = tempfile.TemporaryDirectory(dir="/dev/shm")
        self.addCleanup(shm.cleanup)
        os.environ["AGEHA_FACTS_DIR"] = shm.name  # setUp's tearDown restores it
        procs = [multiprocessing.Process(target=_worker, args=(shm.name, scope, base))
                 for base in (1000.0, 2000.0)]
        for p in procs:
            p.start()
        for p in procs:
            p.join(timeout=WRITER_WAIT_S)
            if p.is_alive():
                p.terminate()
                p.join()
                self.fail("worker did not finish")
            self.assertEqual(p.exitcode, 0)
        recs = mf.load(scope, last=1000)
        self.assertEqual(len(recs), 400)
        self.assertEqual(len({r.at for r in recs}), 400)


class SummaryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._old = os.environ.get("AGEHA_FACTS_DIR")
        os.environ["AGEHA_FACTS_DIR"] = self.tmp.name

    def tearDown(self):
        if self._old is None:
            os.environ.pop("AGEHA_FACTS_DIR", None)
        else:
            os.environ["AGEHA_FACTS_DIR"] = self._old

    def test_counts_and_latest_values(self):
        scope = "s"
        mf.record(_obs(scope, 1.0, ok=True, output_tokens=100, elapsed_s=2.0,
                       stated_context_window=100000, stated_max_output_tokens=32000))
        mf.record(_obs(scope, 2.0, ok=False, overflow=True, error_n_ctx=4096, concurrent=0,
                       output_tokens=1000, elapsed_s=1.0))  # 1000 tps: must not enter the median
        mf.record(_obs(scope, 3.0, ok=False, overflow=True, concurrent=2, rate_limited=True))
        mf.record(_obs(scope, 4.0, ok=True, output_tokens=40, elapsed_s=1.0,
                       stated_context_window=200000))
        mf.record(_obs(scope, 5.0, ok=True, elapsed_s=1.0))                    # no output tokens
        mf.record(_obs(scope, 6.0, ok=True, output_tokens=999, elapsed_s=0.0))  # zero elapsed
        s = mf.summary(scope)
        self.assertEqual(s.calls, 6)
        self.assertEqual(s.failures, 2)
        self.assertEqual(s.overflows, 2)
        self.assertEqual(s.overflows_alone, 1)
        self.assertEqual(s.overflows_concurrent, 1)
        self.assertEqual(s.rate_limits, 1)
        # G3: stated (CLI) and error (reported) limits stay separate, each with the at it came from
        self.assertEqual((s.stated_context_window, s.stated_context_at), (200000, 4.0))
        self.assertEqual((s.stated_max_output_tokens, s.stated_max_output_at), (32000, 1.0))
        self.assertEqual((s.error_n_ctx, s.error_at), (4096, 2.0))
        self.assertEqual(s.last_at, 6.0)
        # the ok-only median is 45.0 (100/2.0, 40/1.0); the not-ok 1000 tps and the zero-elapsed
        # observation would move it or raise if not filtered
        self.assertEqual(s.output_tps, 45.0)
        # median of elapsed_s over all 6 records [2.0, 1.0, 1.0, 1.0, 1.0, 0.0] is 1.0
        self.assertEqual(s.median_elapsed_s, 1.0)

    def test_empty_scope(self):
        s = mf.summary("never recorded")
        self.assertEqual(s.calls, 0)
        self.assertIsNone(s.output_tps)
        self.assertIsNone(s.median_elapsed_s)
        self.assertIsNone(s.last_at)
        self.assertIsNone(s.stated_context_window)
        self.assertIsNone(s.error_n_ctx)

    def test_scopes_lists_sorted_valid_scopes_and_skips_corrupt_files(self):
        self.assertEqual(mf.scopes(), [])
        mf.record(_obs("codex-cli:z", 1.0))
        mf.record(_obs("claude-code:example.test:8081", 2.0))
        # A file with leading garbage followed by a valid record still reports its scope
        p = mf._file("agy-cli:a")
        p.write_text("not json\n" + json.dumps(asdict(_obs("other", 1.0))) + "\n"
                     + json.dumps(asdict(_obs("agy-cli:a", 3.0))) + "\n", encoding="utf-8")
        # An empty or corrupt jsonl file is ignored
        (Path(self.tmp.name) / "empty.jsonl").write_text("", encoding="utf-8")
        (Path(self.tmp.name) / "bad.jsonl").write_text("{broken\n", encoding="utf-8")
        self.assertEqual(mf.scopes(), ["agy-cli:a", "claude-code:example.test:8081", "codex-cli:z"])

    def test_scope_function_and_bounded_lock_wait(self):
        m_ep = Model(name="local", runtime="claude-code", family="f",
                     endpoint="https://alice:pw@Example.Test/v1?k=1", proxy_port=8898)
        self.assertEqual(mf.scope(m_ep), "claude-code:example.test:80")
        m_v6 = Model(name="local6", runtime="claude-code", family="f",
                     endpoint="http://[::1]:8081/path", proxy_port=8898)
        self.assertEqual(mf.scope(m_v6), "claude-code:[::1]:8081")
        m_plain = Model(name="m", runtime="codex-cli", family="f")
        self.assertEqual(mf.scope(m_plain), "codex-cli:m")
        m_bad_port = Model(name="bad", runtime="claude-code", family="f", endpoint="http://h:abc", proxy_port=8898)
        self.assertEqual(mf.scope(m_bad_port), "claude-code:bad")

        lock_path = mf._file("locked-scope")
        locked = threading.Event()
        release = threading.Event()

        def hold():
            with lock_path.open("ab+") as f:
                fcntl.flock(f, fcntl.LOCK_EX)
                locked.set()
                release.wait(timeout=10)
                fcntl.flock(f, fcntl.LOCK_UN)

        t = threading.Thread(target=hold)
        t.start()
        try:
            self.assertTrue(locked.wait(timeout=5))
            with mock.patch.object(mf, "FACTS_LOCK_WAIT_S", 0.15), \
                    mock.patch.object(mf, "FACTS_LOCK_RETRY_S", 0.03):
                with self.assertRaises(TimeoutError) as ctx:
                    mf.record(_obs("locked-scope", 1.0))
            self.assertIn(str(lock_path), str(ctx.exception))
            self.assertRegex(str(ctx.exception), r"\d+\.\d+s")
        finally:
            release.set()
            t.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
