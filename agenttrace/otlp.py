"""Minimal OTLP/HTTP (JSON) span exporter for Langfuse, standard library only.

Langfuse ingests OTLP traces at <host>/api/public/otel/v1/traces with Basic auth (public:secret key).
Configuration comes from ~/.config/agents/langfuse.env (mode 600) or the same keys in the environment:
LANGFUSE_HOST, LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY. Without keys every function is a no-op.

Tracing is telemetry, never a gate: export errors are returned/logged, never raised into the caller.
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

ENV_FILE = Path(os.environ.get("AGENTTRACE_ENV_FILE", Path.home() / ".config/agents/langfuse.env"))
TIMEOUT_S = 5


@dataclass(frozen=True)
class Config:
    host: str
    public_key: str
    secret_key: str

    @property
    def traces_endpoint(self) -> str:
        return self.host.rstrip("/") + "/api/public/otel/v1/traces"

    @property
    def auth_header(self) -> str:
        return "Basic " + base64.b64encode(f"{self.public_key}:{self.secret_key}".encode()).decode()


def load_config() -> Config | None:
    values: dict[str, str] = {}
    if ENV_FILE.is_file():
        for line in ENV_FILE.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                    v = v[1:-1]  # KEY="value" as editors and .env tools write it
                values[k.strip()] = v
    for k in ("LANGFUSE_HOST", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"):
        if os.environ.get(k):
            values[k] = os.environ[k]
    if not all(values.get(k) for k in ("LANGFUSE_HOST", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY")):
        return None
    return Config(values["LANGFUSE_HOST"], values["LANGFUSE_PUBLIC_KEY"], values["LANGFUSE_SECRET_KEY"])


def _value(v) -> dict:
    if isinstance(v, bool):
        return {"boolValue": v}
    if isinstance(v, int):
        return {"intValue": str(v)}
    if isinstance(v, float):
        return {"doubleValue": v}
    if isinstance(v, (list, tuple)) and all(isinstance(x, str) for x in v):
        return {"arrayValue": {"values": [{"stringValue": x} for x in v]}}
    if isinstance(v, (dict, list, tuple)):
        return {"stringValue": json.dumps(v, ensure_ascii=False)}
    return {"stringValue": str(v)}


@dataclass
class Span:
    name: str
    trace_id: str
    span_id: str
    parent_id: str | None
    start_ns: int
    end_ns: int | None = None
    attributes: dict = field(default_factory=dict)
    error: str | None = None

    @property
    def traceparent(self) -> str:
        return f"00-{self.trace_id}-{self.span_id}-01"

    def set(self, **attrs) -> None:
        self.attributes.update({k: v for k, v in attrs.items() if v is not None})

    def to_otlp(self) -> dict:
        d = {"traceId": self.trace_id, "spanId": self.span_id, "name": self.name, "kind": 1,
             "startTimeUnixNano": str(self.start_ns), "endTimeUnixNano": str(self.end_ns or time.time_ns()),
             "attributes": [{"key": k, "value": _value(v)} for k, v in self.attributes.items()],
             "status": {"code": 2, "message": self.error} if self.error else {"code": 1}}
        if self.parent_id:
            d["parentSpanId"] = self.parent_id
        return d


def payload(spans: list[Span], service: str) -> dict:
    return {"resourceSpans": [{
        "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service}}]},
        "scopeSpans": [{"scope": {"name": "agenttrace"}, "spans": [s.to_otlp() for s in spans]}]}]}


def export(spans: list[Span], service: str, cfg: Config | None = None) -> str | None:
    """POST spans; returns an error string, or None on success / when tracing is not configured."""
    cfg = cfg or load_config()
    if cfg is None or not spans:
        return None
    req = urllib.request.Request(cfg.traces_endpoint, data=json.dumps(payload(spans, service)).encode(),
                                 headers={"Content-Type": "application/json", "Authorization": cfg.auth_header,
                                          "x-langfuse-ingestion-version": "4"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
            return None if 200 <= r.status < 300 else f"HTTP {r.status}"
    except (urllib.error.URLError, OSError) as e:
        return f"{type(e).__name__}: {e}"


class Tracer:
    """Collects spans of one trace and exports them in one batch (flush)."""

    def __init__(self, service: str, trace_name: str, session_id: str | None = None, tags: tuple[str, ...] = (),
                 cfg: Config | None = None):
        self.service, self.cfg = service, cfg if cfg is not None else load_config()
        self.trace_id = secrets.token_hex(16)
        self.trace_attrs = {"langfuse.trace.name": trace_name, "langfuse.session.id": session_id,
                            "langfuse.trace.tags": list(tags)}
        self.spans: list[Span] = []
        self._stack: list[Span] = []

    @property
    def enabled(self) -> bool:
        return self.cfg is not None

    def start(self, name: str, kind: str = "span", **attrs) -> Span:
        parent = self._stack[-1] if self._stack else None
        s = Span(name, self.trace_id, secrets.token_hex(8), parent.span_id if parent else None, time.time_ns())
        if parent is None:
            s.set(**self.trace_attrs)
        s.set(**{"langfuse.observation.type": kind}, **attrs)
        self.spans.append(s)
        return s

    def open_root(self, name: str, kind: str = "agent", input=None, **attrs) -> Span:
        """Open the root span without a with-block; close it with tracing.close_root()."""
        s = self.start(name, kind, **attrs)
        if input is not None:
            s.set(**{"langfuse.observation.input": input if isinstance(input, str) else json.dumps(input)})
        self._stack.append(s)
        return s

    @contextmanager
    def span(self, name: str, kind: str = "span", **attrs):
        s = self.start(name, kind, **attrs)
        self._stack.append(s)
        try:
            yield s
        except BaseException as e:
            s.error = f"{type(e).__name__}: {e}"[:500]
            raise
        finally:
            s.end_ns = time.time_ns()
            self._stack.pop()

    @property
    def traceparent(self) -> str | None:
        return self._stack[-1].traceparent if (self.enabled and self._stack) else None

    def flush(self) -> str | None:
        err = export(self.spans, self.service, self.cfg) if self.enabled else None
        self.spans = [s for s in self.spans if s.end_ns is None]
        return err


def metadata(**kv) -> dict:
    """Langfuse observation metadata attributes."""
    return {f"langfuse.observation.metadata.{k}": v for k, v in kv.items() if v is not None}
