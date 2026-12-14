"""The proxy logs how each response's output splits into thinking, text and tool input, relaying it unchanged."""

import http.client
import importlib.util
import io
import json
import os
import sys
import threading
import unittest
from contextlib import redirect_stderr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

PROXY = Path(__file__).resolve().parent.parent / "adapters" / "anthropic_proxy.py"


def _load():
    spec = importlib.util.spec_from_file_location("_test_anthropic_proxy_out", PROXY)
    assert spec is not None and spec.loader is not None
    with mock.patch.dict(os.environ, {"AGEHA_PROXY_UPSTREAM": "http://127.0.0.1:1"}):
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    return mod


def _sse(*events) -> bytes:
    out = b""
    for ev in events:
        if isinstance(ev, bytes):
            out += ev
        else:
            out += b"event: %s\ndata: %s\n\n" % (ev["type"].encode(), json.dumps(ev).encode())
    return out


STREAM = _sse(
    {"type": "message_start", "message": {"usage": {"output_tokens": 1}}},
    {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "a" * 10}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "b" * 5}},
    {"type": "content_block_stop", "index": 0},
    {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
    {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "xyz"}},
    {"type": "content_block_start", "index": 2, "content_block": {"type": "tool_use", "name": "W", "input": {}}},
    {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '{"a":1}'}},
    {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 20}},
    {"type": "message_stop"},
)


class _Upstream:
    """A fake upstream that answers every request with a fixed status, content type and body."""

    def __init__(self, status: int, ctype: str, payload: bytes):
        outer = self
        self.requests: list[bytes] = []

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *a):
                pass

            def do_POST(self):
                outer.requests.append(self.rfile.read(int(self.headers.get("content-length") or 0)))
                self.send_response(status)
                self.send_header("content-type", ctype)
                self.end_headers()
                self.wfile.write(payload)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class ProxyOutputTest(unittest.TestCase):
    def setUp(self):
        self.mod = _load()

    def _call(self, status, ctype, payload, req=None, headers=None):
        up = _Upstream(status, ctype, payload)
        self.addCleanup(up.close)
        self.mod.UPSTREAM_HOST, self.mod.UPSTREAM_PORT = "127.0.0.1", up.port
        proxy = ThreadingHTTPServer(("127.0.0.1", 0), self.mod.Handler)
        threading.Thread(target=proxy.serve_forever, daemon=True).start()
        self.addCleanup(proxy.server_close)
        self.addCleanup(proxy.shutdown)
        body = json.dumps(req or {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 8}).encode()
        err = io.StringIO()
        with redirect_stderr(err):
            c = http.client.HTTPConnection("127.0.0.1", proxy.server_address[1], timeout=10)
            c.request("POST", "/v1/messages", body=body, headers=headers or {})
            got = c.getresponse().read()
            c.close()
            proxy.shutdown()
            proxy.server_close()  # joins the handler threads, so their log lines are captured
        lines = [ln for ln in err.getvalue().splitlines() if ln.startswith("output: ")]
        return got, lines, err.getvalue()

    def test_g1_stream_counted_and_relayed_unchanged(self):
        got, lines, _ = self._call(200, "text/event-stream", STREAM)
        self.assertEqual(got, STREAM)
        self.assertEqual(len(lines), 1)
        out = json.loads(lines[0][len("output: "):])
        self.assertEqual(out, {"thinking_chars": 15, "text_chars": 3, "tool_input_chars": 7, "output_tokens": 20,
                               "blocks": {"thinking": 1, "text": 1, "tool_use": 1}, "thinking_budget": 0})

    def test_g2_non_streamed_json_counted(self):
        payload = json.dumps({"content": [
            {"type": "thinking", "thinking": "a" * 15},
            {"type": "text", "text": "xyz"},
            {"type": "tool_use", "id": "t", "name": "W", "input": {"a": 1}},
        ], "usage": {"input_tokens": 4, "output_tokens": 20}}, indent=1).encode()
        self.assertIn(b"\n", payload)  # spans several lines, as a pretty-printed body would
        got, lines, _ = self._call(200, "application/json", payload)
        self.assertEqual(got, payload)
        out = json.loads(lines[0][len("output: "):])
        self.assertEqual((out["thinking_chars"], out["text_chars"], out["tool_input_chars"], out["output_tokens"]),
                         (15, 3, 7, 20))
        self.assertEqual(out["blocks"], {"thinking": 1, "text": 1, "tool_use": 1})

    def test_g3_malformed_data_lines_relayed_and_ignored(self):
        payload = b"data: {not json\n\ndata: [1,2]\n\ndata: \n\n" + STREAM
        got, lines, _ = self._call(200, "text/event-stream", payload)
        self.assertEqual(got, payload)
        out = json.loads(lines[0][len("output: "):])
        self.assertEqual((out["thinking_chars"], out["text_chars"], out["tool_input_chars"], out["output_tokens"]),
                         (15, 3, 7, 20))

    def test_thinking_budget_is_the_one_forwarded(self):
        req = {"messages": [{"role": "user", "content": "hi"}], "thinking": {"type": "enabled", "budget_tokens": 9000}}
        _, lines, _ = self._call(200, "text/event-stream", STREAM, req=req, headers={self.mod.BUDGET_HEADER: "4096"})
        self.assertEqual(json.loads(lines[0][len("output: "):])["thinking_budget"], 4096)
        _, lines, _ = self._call(200, "text/event-stream", STREAM, req=req)
        self.assertEqual(json.loads(lines[0][len("output: "):])["thinking_budget"], 9000)

    def test_error_response_has_no_output_line(self):
        payload = b'{"error": {"message": "bad"}}'
        got, lines, _ = self._call(400, "application/json", payload)
        self.assertEqual(got, payload)
        self.assertEqual(lines, [])

    def test_counting_failure_does_not_change_relay(self):
        with mock.patch.object(self.mod.OutputCount, "feed_sse", side_effect=RuntimeError("boom")):
            got, lines, err = self._call(200, "text/event-stream", STREAM)
        self.assertEqual(got, STREAM)
        self.assertEqual(lines, [])
        self.assertIn("output count failed: RuntimeError", err)

    def test_no_content_logged(self):
        secret = "SECRET-CONTENT"
        stream = _sse({"type": "content_block_delta", "delta": {"type": "text_delta", "text": secret}})
        _, _, err = self._call(200, "text/event-stream", stream)
        self.assertNotIn(secret, err)


if __name__ == "__main__":
    sys.exit(unittest.main())
