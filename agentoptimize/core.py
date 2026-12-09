"""agent-optimize run: weekly metrics with week-over-week deltas and a Japanese report, announced at session start.

Reads Langfuse (via agenttrace) and the agent-task event log; writes only under its own state dir. It calls no
LLM, changes no repository and pushes nothing. Proposals for harness changes come later, gated by a regression
suite the optimizer cannot see (docs/ARCHITECTURE.md).

State dir ($AGENT_OPTIMIZE_STATE_DIR, else $XDG_STATE_HOME/agent-optimize):
  metrics.jsonl            one line per run: {"date", "metrics", "delta"}
  report-YYYY-MM-DD-HHMMSS.md   one Japanese report per run (never overwritten)
  pending                  path of the newest report the user has not acknowledged
  lock                     flock; a second concurrent run exits 0 without writing anything
"""

from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from agentkit.text import msg

from . import metrics as M

FETCH_LIMIT = 20000
TOP = 5


def state_dir() -> Path:
    env = os.environ.get("AGENT_OPTIMIZE_STATE_DIR")
    if env:
        return Path(env)
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "agent-optimize"


@dataclass
class Result:
    outcome: str                     # "ok" | "no_data" | "error" | "locked"
    report: Path | None = None
    error: str = ""
    notes: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- inputs

def load_analysis(days: float) -> tuple[dict | None, list[str]]:
    """The trace analysis (None = no trace data) and notes for the report. Raises on a bad explicit input."""
    explicit = os.environ.get("AGENT_OPTIMIZE_TRACE_JSON")
    if explicit is not None:
        d = json.loads(Path(explicit).read_text())
        if not isinstance(d, dict):
            raise ValueError(f"{explicit} must hold a JSON object")
        return d, []
    from agenttrace import otlp, report
    try:
        cfg = otlp.load_config()
    except Exception as e:  # missing or unreadable Langfuse config: report it, the task metrics still count
        return None, [msg("optimize.config_unreadable", error=type(e).__name__, detail=e)]
    if cfg is None:
        return None, [msg("optimize.not_configured")]
    try:
        obs = report.fetch(cfg, days, FETCH_LIMIT)
    except Exception as e:
        return None, [msg("optimize.fetch_failed", error=type(e).__name__, detail=e)]
    if not obs:
        return None, [msg("optimize.no_traces")]
    analysis = report.analyze(obs)
    analysis["repeated_tool_calls"] = report.repeated_tool_calls(obs)  # analyze() caps these at 20
    analysis["failing_tools"] = report.failing_tools(obs)
    notes = []
    if len(obs) >= FETCH_LIMIT:
        notes.append(msg("optimize.fetch_limit"))
    return analysis, notes


def finished_tasks(days: float) -> list[dict]:
    """Tasks that ended in the period, from task state (the event log records `contract_pinned`)."""
    from agentkit import events, store
    since = dt.datetime.now().timestamp() - days * 86400
    out = []
    for t in store.all_tasks():
        if t.updated < since or t.status.value == "running":
            continue
        pinned = any(e.type == "contract_pinned" for e in events.for_task(t.id))
        out.append({"status": t.status.value, "stop_reason": t.stop_reason, "rounds": len(t.rounds), "pinned": pinned})
    return out


# ---------------------------------------------------------------- outputs

def _last_metrics(state: Path) -> dict | None:
    f = state / "metrics.jsonl"
    if not f.is_file():
        return None
    for line in reversed(f.read_text(encoding="utf-8").splitlines()):
        if line.strip():
            try:
                m = json.loads(line).get("metrics")
            except (ValueError, AttributeError):
                return None  # an unreadable history line: no delta this week, the next run starts fresh
            return m if isinstance(m, dict) else None
    return None


def _fmt(v) -> str:
    if v is None:
        return "-"
    return f"{v:,}" if isinstance(v, int) else f"{v:,.1f}"


def _table(rows: list[dict], cols: list[tuple[str, str]]) -> list[str]:
    out = ["| " + " | ".join(h for _, h in cols) + " |", "|" + "---|" * len(cols)]
    for r in rows[:TOP]:
        out.append("| " + " | ".join(str(r.get(k, "")).replace("|", "\\|").replace("\n", " ") for k, _ in cols) + " |")
    return out


def render(outcome: str, days: float, cur: dict | None, prev: dict | None, d: dict | None,
           analysis: dict | None, notes: list[str], error: str = "") -> str:
    title = msg(f"optimize.outcome.{outcome}")
    lines = [msg("optimize.report.title", now=dt.datetime.now()), "",
             msg("optimize.report.result", title=title), msg("optimize.report.period", days=days), ""]
    lines += [f"> {n}" for n in notes]
    if error:
        lines += ["", msg("optimize.report.error_heading"), "", "```", error, "```"]
    if cur:
        lines += ["", msg("optimize.report.metrics_heading"), "", msg("optimize.report.metrics_header"),
                  "|---|---|---|---|---|"]
        for k in M.METRIC_KEYS:
            if k in cur:
                dd = (d or {}).get(k, {})
                lines.append(f"| {msg(f"optimize.metric.{k}")} | {_fmt((prev or {}).get(k))} | {_fmt(cur.get(k))} | "
                             f"{_fmt(dd.get('abs'))} | {_fmt(dd.get('pct'))} |")
    if analysis:
        prefill = sorted(((a, v) for a, v in (analysis.get("uncached_prefill") or {}).get("by_agent", {}).items()),
                         key=lambda kv: -kv[1].get("uncached_tokens", 0))
        if prefill:
            lines += ["", msg("optimize.report.prefill_heading"), ""]
            lines += _table([{"agent": a, **v} for a, v in prefill],
                            [("agent", msg("optimize.column.agent")), ("requests", msg("optimize.column.requests")),
                             ("uncached_tokens", msg("optimize.column.uncached_tokens"))])
        sft = analysis.get("slow_first_token") or {}
        if sft.get("requests"):
            lines += ["", msg("optimize.report.slow_first_token", slow=sft.get("slow"), requests=sft.get("requests"),
                              seconds=sft.get("slow_seconds"))]
        if analysis.get("repeated_tool_calls"):
            lines += ["", msg("optimize.report.repeated_heading"), ""]
            lines += _table(analysis["repeated_tool_calls"], [("call", msg("optimize.column.call")), ("times", msg("optimize.column.times"))])
        if analysis.get("failing_tools"):
            lines += ["", msg("optimize.report.failing_heading"), ""]
            lines += _table(analysis["failing_tools"], [("tool", msg("optimize.column.tool")), ("error", msg("optimize.column.error")),
                                                        ("count", msg("optimize.column.times"))])
    lines += ["", msg("optimize.report.ack_hint"), ""]
    return "\n".join(lines)


def _new_report_path(state: Path) -> Path:
    stem = f"report-{dt.datetime.now():%Y-%m-%d-%H%M%S}"
    p, n = state / f"{stem}.md", 1
    while p.exists():
        n += 1
        p = state / f"{stem}-{n}.md"
    return p


def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def run(days: float = 7, dry_run: bool = False) -> Result:
    state = state_dir()
    state.mkdir(parents=True, exist_ok=True)
    with open(state / "lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return Result("locked")
        return _run_locked(state, days, dry_run)


def _run_locked(state: Path, days: float, dry_run: bool) -> Result:
    prev = _last_metrics(state)
    analysis, notes, cur, d, error = None, [], None, None, ""
    try:
        analysis, notes = load_analysis(days)
        cur = {**(M.trace_metrics(analysis) if analysis is not None else {}), **M.task_metrics(finished_tasks(days))}
        d = M.delta(cur, prev)
        outcome = "ok" if analysis is not None else "no_data"
    except Exception as e:  # any failure becomes an error report, so a broken week is visible, not silent
        outcome, error = "error", f"{type(e).__name__}: {e}"
    report = _new_report_path(state)
    _write_atomic(report, render(outcome, days, cur, prev, d, analysis, notes, error))
    if not dry_run:
        if cur is not None and outcome != "error":
            with open(state / "metrics.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps({"date": dt.datetime.now().isoformat(timespec="seconds"), "metrics": cur,
                                    "delta": d}, ensure_ascii=False) + "\n")
        _write_atomic(state / "pending", str(report))
    return Result(outcome, report, error, notes)


def pending() -> Path | None:
    f = state_dir() / "pending"
    if not f.is_file():
        return None
    p = Path(f.read_text().strip())
    return p if p.is_file() else None


def ack() -> bool:
    f = state_dir() / "pending"
    if f.is_file():
        f.unlink()
        return True
    return False
