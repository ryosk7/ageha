"""agent-task tracing: one Langfuse trace per task run, a span per phase, child agents nested via TRACEPARENT.

`current` is the tracer of the running task (None outside a task). agents._run and reviewers._exec pass
current.traceparent to child CLIs; claude -p nests its own spans under it when its OTel tracing is on.
"""

from __future__ import annotations

import contextlib
import json
import sys

from agenttrace.otlp import Tracer, metadata  # noqa: F401  (re-exported)

current: Tracer | None = None


def begin(task_id: str, title: str, mode: str) -> Tracer:
    global current
    current = Tracer("agent-task", f"agent-task: {title}", session_id=task_id, tags=("agent-task", mode))
    return current


def traceparent() -> str | None:
    return current.traceparent if current else None


def annotate(input=None, output=None, level=None, **attrs) -> None:
    """Set attributes on the innermost open span, if tracing."""
    if current is not None and current._stack:
        current._stack[-1].set(**_io(input, output, level), **attrs)


def close_root(output=None, level=None, **attrs) -> None:
    """End every open span (the root last), then export the trace. Called once per run, from _report."""
    global current
    if current is None:
        return
    import time
    if current._stack:
        current._stack[0].set(**_io(None, output, level), **attrs)
    while current._stack:
        current._stack.pop().end_ns = time.time_ns()
    flush()
    current = None


def flush() -> None:
    if current is not None:
        err = current.flush()
        if err:
            print(f"[agent-task] tracing: export to Langfuse failed ({err}); the task is unaffected", file=sys.stderr)


def usage_attrs(usage: dict | None) -> dict:
    """claude -p usage -> Langfuse usage/cost attributes on a span."""
    if not usage:
        return {}
    u = usage.get("usage") or {}
    details = {"input": u.get("input_tokens"), "output": u.get("output_tokens"),
               "cache_read_input_tokens": u.get("cache_read_input_tokens"),
               "cache_creation_input_tokens": u.get("cache_creation_input_tokens")}
    out = {"langfuse.observation.usage_details": {k: v for k, v in details.items() if isinstance(v, int)}}
    if isinstance(usage.get("total_cost_usd"), (int, float)):
        out["langfuse.observation.cost_details"] = {"total": usage["total_cost_usd"]}
    out.update(metadata(num_turns=usage.get("num_turns"), duration_ms=usage.get("duration_ms"),
                        duration_api_ms=usage.get("duration_api_ms")))
    return out


def phase(name: str, kind: str = "span", input=None, output=None, level=None, **attrs):
    """Span for one phase of the task; a no-op context when no task trace is active."""
    if current is None:
        return contextlib.nullcontext()
    return current.span(name, kind, **_io(input, output, level), **attrs)


def _io(input=None, output=None, level=None) -> dict:
    out = {}
    if input is not None:
        out["langfuse.observation.input"] = _clip(input)
    if output is not None:
        out["langfuse.observation.output"] = _clip(output)
    if level is not None:
        out["langfuse.observation.level"] = level
    return out


def _clip(v, limit: int = 20000) -> str:
    text = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + f"... [{len(text) - limit} chars truncated]"


def annotate_round(n: int, review: dict) -> None:
    """Round summary on the root span: what the loop costs per round is the first thing to optimize."""
    blocking = [f for f in review["findings"] if f["severity"] == "blocking"]
    if current is not None and current._stack:
        current._stack[0].set(**metadata(**{f"round_{n}_verdict": review["verdict"],
                                            f"round_{n}_blocking": len(blocking),
                                            f"round_{n}_blocking_by": sorted({f.get("reviewer", "claude") for f in blocking})}))
