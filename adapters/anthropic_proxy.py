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
        while True:
            try:
                line = resp.readline()
            except Exception:
                break
            if not line:
                break
            self.wfile.write(line)
            self.wfile.flush()
        conn.close()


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
