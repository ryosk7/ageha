#!/usr/bin/env python3
"""Anthropic Messages API adapter between Claude Code and an Anthropic-compatible server (e.g. llama.cpp).

Started by agentkit/runtimes.py for a model whose profile has an `endpoint`. Upstream is plain HTTP; the
Authorization / x-api-key headers are not forwarded.
Env: AGEHA_PROXY_UPSTREAM (http://host:port), AGEHA_PROXY_PORT (listen port on 127.0.0.1).
Thinking cap: the x-ageha-thinking-budget request header (set by the harness from the model's traits, see
agentkit/fit.py) caps thinking.budget_tokens for that request; the header is not forwarded.

Claude Code sends mid-conversation `system` messages. Many local chat templates require system messages to come
first, so llama.cpp rejects them. This adapter folds mid-conversation system/developer messages into the
top-level `system` array and forwards everything else unchanged.
"""
import http.client
import json
import os
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_UP = urllib.parse.urlsplit(os.environ.get("AGEHA_PROXY_UPSTREAM", ""))
UPSTREAM_HOST, UPSTREAM_PORT = _UP.hostname or "", _UP.port or 80
LISTEN_HOST = "127.0.0.1"
LISTEN_PORT = int(os.environ.get("AGEHA_PROXY_PORT", "8898"))
BUDGET_HEADER = "x-ageha-thinking-budget"
TIMEOUT = 1800
DROP_HEADERS = {"host", "content-length", "connection", "authorization", "x-api-key", BUDGET_HEADER}


def clamp_thinking(d: dict, cap: int) -> bool:
    """A model that thinks until its output cap writes nothing (2026-12-09: 5 x 16384-token turns, no Write);
    llama.cpp honours thinking.budget_tokens. cap 0 = forward unchanged."""
    t = d.get("thinking")
    sys.stderr.write("request thinking=%s max_tokens=%s cap=%s\n" % (json.dumps(t), d.get("max_tokens"), cap))
    if not cap:
        return False
    cur = t.get("budget_tokens") if isinstance(t, dict) and t.get("type") == "enabled" else None
    budget = min(cur, cap) if isinstance(cur, int) else cap
    d["thinking"] = {"type": "enabled", "budget_tokens": budget}
    return True


def rewrite(body: bytes, cap: int = 0) -> bytes:
    try:
        d = json.loads(body)
    except Exception:
        return body
    msgs = d.get("messages")
    if not isinstance(msgs, list):
        return body
    changed = clamp_thinking(d, cap)
    extra, kept = [], []
    for m in msgs:
        if isinstance(m, dict) and m.get("role") in ("system", "developer"):
            c = m.get("content")
            if isinstance(c, str):
                c = [{"type": "text", "text": c}]
            if isinstance(c, list):
                extra.extend(b for b in c if isinstance(b, dict))
        else:
            kept.append(m)
    if not extra:
        return json.dumps(d, ensure_ascii=False).encode("utf-8") if changed else body
    sysv = d.get("system")
    if isinstance(sysv, str):
        sysv = [{"type": "text", "text": sysv}]
    if not isinstance(sysv, list):
        sysv = []
    d["system"] = sysv + extra
    d["messages"] = kept
    return json.dumps(d, ensure_ascii=False).encode("utf-8")


def content_shape(body: bytes) -> str:
    """Block types per message (no text), for diagnosing chat-template rejections."""
    try:
        d = json.loads(body)
    except Exception:
        return "unparseable"
    out = []
    for m in d.get("messages", []):
        c = m.get("content")
        if isinstance(c, str):
            out.append("%s:str" % m.get("role"))
            continue
        parts = []
        for b in c or []:
            t = b.get("type")
            if t == "tool_result" and isinstance(b.get("content"), list):
                t += "[" + ",".join(x.get("type", "?") for x in b["content"]) + "]"
            parts.append(t)
        out.append("%s:%s" % (m.get("role"), "+".join(parts)))
    return " | ".join(out)


def applied_budget(body: bytes) -> int:
    """thinking.budget_tokens of the body actually forwarded; 0 if thinking is absent or not enabled."""
    try:
        t = json.loads(body).get("thinking")
        b = t.get("budget_tokens") if isinstance(t, dict) and t.get("type") == "enabled" else 0
        return b if isinstance(b, int) else 0
    except Exception:
        return 0


class OutputCount:
    """How a response's output splits into thinking, text and tool input (counts only, never content)."""

    DELTA = {"thinking_delta": ("thinking", "thinking_chars"), "text_delta": ("text", "text_chars"),
             "input_json_delta": ("partial_json", "tool_input_chars")}

    def __init__(self, thinking_budget: int):
        self.c = {"thinking_chars": 0, "text_chars": 0, "tool_input_chars": 0, "output_tokens": 0}
        self.blocks: dict[str, int] = {}
        self.budget = thinking_budget

    def _block(self, t):
        self.blocks[str(t)] = self.blocks.get(str(t), 0) + 1

    def _tokens(self, usage):
        if isinstance(usage, dict) and isinstance(usage.get("output_tokens"), int):
            self.c["output_tokens"] = usage["output_tokens"]

    def feed_sse(self, line: bytes) -> None:
        if not line.startswith(b"data:"):
            return
        try:
            ev = json.loads(line[5:])
        except Exception:
            return
        if not isinstance(ev, dict):
            return
        kind = ev.get("type")
        if kind == "content_block_delta" and isinstance(ev.get("delta"), dict):
            d = ev["delta"]
            field, key = self.DELTA.get(d.get("type"), (None, None))
            if key and isinstance(d.get(field), str):
                self.c[key] += len(d[field])
        elif kind == "content_block_start" and isinstance(ev.get("content_block"), dict):
            self._block(ev["content_block"].get("type"))
        elif kind == "message_delta":
            self._tokens(ev.get("usage"))

    def feed_json(self, body: bytes) -> None:
        try:
            d = json.loads(body)
        except Exception:
            return
        if not isinstance(d, dict):
            return
        for b in d.get("content") or []:
            if not isinstance(b, dict):
                continue
            t = b.get("type")
            self._block(t)
            if t == "thinking" and isinstance(b.get("thinking"), str):
                self.c["thinking_chars"] += len(b["thinking"])
            elif t == "text" and isinstance(b.get("text"), str):
                self.c["text_chars"] += len(b["text"])
            elif t == "tool_use" and "input" in b:
                self.c["tool_input_chars"] += len(json.dumps(b["input"], ensure_ascii=False, separators=(",", ":")))
        self._tokens(d.get("usage"))

    def line(self) -> str:
        out = dict(self.c, blocks=self.blocks, thinking_budget=self.budget)
        return "output: %s\n" % json.dumps(out, separators=(",", ":"))


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.log_date_time_string(), fmt % args))

    def _send_simple(self, code, payload):
        self.send_response(code)
        self.send_header("content-type", "text/plain")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if self.path.rstrip("/") in ("", "/healthz"):
            self._send_simple(200, b"ok")
        else:
            self._forward("GET")

    def do_HEAD(self):
        code = 200 if self.path.rstrip("/") in ("", "/healthz", "/api/hello") else 501
        self.send_response(code)
        self.send_header("content-length", "0")
        self.end_headers()

    def do_POST(self):
        self._forward("POST")

    def _forward(self, method):
        n = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(n) if n else b""
        if method == "POST" and "/v1/messages" in self.path:
            body = rewrite(body, int(self.headers.get(BUDGET_HEADER) or 0))
        headers = {k: v for k, v in self.headers.items() if k.lower() not in DROP_HEADERS}
        headers["content-length"] = str(len(body))
        conn = http.client.HTTPConnection(UPSTREAM_HOST, UPSTREAM_PORT, timeout=TIMEOUT)
        try:
            conn.request(method, self.path, body=body if method == "POST" else None, headers=headers)
            resp = conn.getresponse()
        except Exception as e:
            self._send_simple(502, ("anthropic_proxy upstream error: %s" % e).encode())
            return
        if resp.status >= 400 and "/v1/messages" in self.path:
            sys.stderr.write("upstream %s; content shape: %s\n" % (resp.status, content_shape(body)))
        self.send_response(resp.status)
        for k, v in resp.getheaders():
            if k.lower() not in ("transfer-encoding", "connection"):
                self.send_header(k, v)
        self.end_headers()
        count = None
        if method == "POST" and "/v1/messages" in self.path and resp.status < 400:
            count = OutputCount(applied_budget(body))
            sse = "text/event-stream" in (resp.getheader("content-type") or "")
        buffered, count_err = [], None
        while True:
            try:
                line = resp.readline()
            except Exception:
                break
            if not line:
                break
            self.wfile.write(line)
            self.wfile.flush()
            if count is not None:
                try:
                    count.feed_sse(line) if sse else buffered.append(line)
                except Exception as e:
                    count, count_err = None, e
        conn.close()
        if count is not None:
            try:
                if not sse:
                    count.feed_json(b"".join(buffered))
                sys.stderr.write(count.line())
            except Exception as e:
                count_err = e
        if count_err is not None:
            sys.stderr.write("output count failed: %s\n" % type(count_err).__name__)


def main():
    if not UPSTREAM_HOST:
        sys.exit("anthropic_proxy: AGEHA_PROXY_UPSTREAM is not set")
    srv = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), Handler)
    srv.daemon_threads = True
    sys.stderr.write("anthropic_proxy %s:%s -> http://%s:%s\n" % (LISTEN_HOST, LISTEN_PORT, UPSTREAM_HOST, UPSTREAM_PORT))
    sys.stderr.flush()
    srv.serve_forever()


if __name__ == "__main__":
    main()
