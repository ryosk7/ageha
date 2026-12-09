"""Find waste in agent traces stored in Langfuse (v4 events_only: read via /api/public/v2/observations).

Each analysis is a pure function over observation dicts (tested with fixtures); fetch() does the I/O.
What it looks for, and why it is waste:
- uncached prefill: LLM requests whose input is large and mostly not served from cache. On the local
  llama.cpp this is pure wait time (the ~22k-token Claude Code system prompt + tools, re-read per call).
- repeated tool calls: the same command / file read several times in one trace (the agent lost context or loops).
- failing tools: tool executions that failed, by tool and error class.
- slow first token: requests whose time to first token dominates their latency.
- agent-task rounds: tasks that needed several rounds or escalated, and which reviewer blocked each round.
"""

from __future__ import annotations

import base64
import collections
import datetime as dt
import json
import urllib.parse
import urllib.request

from .otlp import Config

FIELDS = "core,basic,usage,metadata,model"


def fetch(cfg: Config, days: float, limit: int = 20000) -> list[dict]:
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    out, cursor = [], None
    while len(out) < limit:
        q = {"fields": FIELDS, "limit": "1000", "fromStartTime": since}
        if cursor:
            q["cursor"] = cursor
        req = urllib.request.Request(f"{cfg.host.rstrip('/')}/api/public/v2/observations?{urllib.parse.urlencode(q)}",
                                     headers={"Authorization": cfg.auth_header})
        with urllib.request.urlopen(req, timeout=30) as r:
            page = json.load(r)
        out += page.get("data", [])
        cursor = (page.get("meta") or {}).get("cursor")
        if not cursor or not page.get("data"):
            break
    return out


def _attr(o: dict, key: str):
    return (o.get("metadata") or {}).get(f"attributes.{key}")


def _agent(o: dict) -> str:
    m = o.get("metadata") or {}
    svc = m.get("resourceAttributes.service.name") or "?"
    model = o.get("model") or _attr(o, "model") or ""
    return f"{svc} [{model}]" if model else svc


def _llm(obs: list[dict]) -> list[dict]:
    return [o for o in obs if o.get("type") == "GENERATION" and (o.get("inputUsage") or o.get("outputUsage"))]


def usage_by_agent(obs: list[dict]) -> list[dict]:
    acc: dict[str, dict] = collections.defaultdict(lambda: {"calls": 0, "input": 0, "output": 0, "cached": 0,
                                                            "seconds": 0.0, "cost": 0.0})
    for o in _llm(obs):
        a = acc[_agent(o)]
        a["calls"] += 1
        a["input"] += o.get("inputUsage") or 0
        a["output"] += o.get("outputUsage") or 0
        a["cached"] += (o.get("usageDetails") or {}).get("input_cached_tokens", 0) or (_attr(o, "cache_read_tokens") or 0)
        a["seconds"] += o.get("latency") or 0
        a["cost"] += o.get("totalCost") or 0
    return sorted(({"agent": k, **v} for k, v in acc.items()), key=lambda r: -r["input"])


def uncached_prefill(obs: list[dict], min_input: int = 8000, max_cached_ratio: float = 0.2) -> dict:
    hits = []
    for o in _llm(obs):
        inp = o.get("inputUsage") or 0
        cached = (o.get("usageDetails") or {}).get("input_cached_tokens", 0) or (_attr(o, "cache_read_tokens") or 0)
        if inp >= min_input and cached <= inp * max_cached_ratio:
            hits.append({"agent": _agent(o), "input": inp, "cached": cached,
                         "ttft_s": (_attr(o, "ttft_ms") or 0) / 1000, "latency_s": o.get("latency") or 0})
    by = collections.defaultdict(lambda: {"requests": 0, "uncached_tokens": 0, "ttft_s": 0.0})
    for h in hits:
        b = by[h["agent"]]
        b["requests"] += 1
        b["uncached_tokens"] += h["input"] - h["cached"]
        b["ttft_s"] += h["ttft_s"]
    return {"requests": len(hits), "by_agent": dict(by)}


def _tool_key(o: dict) -> str | None:
    for k in ("full_command", "file_path", "tool_input", "gen_ai.tool.call.arguments"):
        v = _attr(o, k)
        if v:
            return f"{o.get('name')}: {str(v)[:200]}"
    return None


def repeated_tool_calls(obs: list[dict], min_repeats: int = 3) -> list[dict]:
    per = collections.Counter()
    for o in obs:
        if o.get("type") == "TOOL" and not str(o.get("name", "")).startswith("claude_code."):
            key = _tool_key(o)
            if key:
                per[(o["traceId"], key)] += 1
    return [{"trace": t, "call": k, "times": n} for (t, k), n in per.most_common() if n >= min_repeats]


def failing_tools(obs: list[dict]) -> list[dict]:
    c = collections.Counter()
    for o in obs:
        if o.get("name") == "claude_code.tool.execution" and _attr(o, "success") is False:
            c[(_attr(o, "tool_name") or "?", _attr(o, "error_class") or "?")] += 1
        elif o.get("type") == "TOOL" and o.get("level") == "ERROR":
            c[(o.get("name"), "error")] += 1
    return [{"tool": t, "error": e, "count": n} for (t, e), n in c.most_common()]


def slow_first_token(obs: list[dict], min_ttft_s: float = 10.0) -> dict:
    ttfts = [(_attr(o, "ttft_ms") or 0) / 1000 for o in _llm(obs)]
    slow = [t for t in ttfts if t >= min_ttft_s]
    return {"requests": len(ttfts), "slow": len(slow), "slow_seconds": round(sum(slow), 1)}


def agent_tasks(obs: list[dict]) -> list[dict]:
    rows = []
    for o in obs:
        m = o.get("metadata") or {}
        if o.get("name") == "agent-task run" and o.get("parentObservationId") is None:
            blocked = {k.split("round_")[1].split("_")[0]: v for k, v in m.items() if k.endswith("_blocking_by")}
            rows.append({"task": o.get("sessionId") or m.get("attributes.langfuse.session.id"),
                         "status": m.get("status") or m.get("attributes.langfuse.observation.metadata.status"),
                         "rounds": m.get("rounds") or m.get("attributes.langfuse.observation.metadata.rounds"),
                         "minutes": round((o.get("latency") or 0) / 60, 1), "blocking_by_round": blocked})
    return rows


def phase_time(obs: list[dict]) -> list[dict]:
    """Seconds spent per agent-task phase kind (implement / verify / review ...), across tasks."""
    acc = collections.defaultdict(lambda: {"count": 0, "seconds": 0.0})
    for o in obs:
        n = str(o.get("name", ""))
        if n.startswith("round ") and ": " in n:
            kind = n.split(": ", 1)[1]
        elif n == "contract review":
            kind = n
        else:
            continue
        acc[kind]["count"] += 1
        acc[kind]["seconds"] += o.get("latency") or 0
    return sorted(({"phase": k, **v} for k, v in acc.items()), key=lambda r: -r["seconds"])


def analyze(obs: list[dict]) -> dict:
    return {"observations": len(obs), "traces": len({o.get("traceId") for o in obs}),
            "usage_by_agent": usage_by_agent(obs), "uncached_prefill": uncached_prefill(obs),
            "slow_first_token": slow_first_token(obs), "repeated_tool_calls": repeated_tool_calls(obs)[:20],
            "failing_tools": failing_tools(obs)[:20], "agent_tasks": agent_tasks(obs), "phase_time": phase_time(obs)}


def render(a: dict) -> str:
    L = [f"# agent trace report: {a['observations']} observations, {a['traces']} traces", "",
         "## LLM usage by agent (sorted by input tokens)",
         "| agent | calls | input | cached | output | seconds | cost $ |", "|---|---|---|---|---|---|---|"]
    for r in a["usage_by_agent"]:
        L.append(f"| {r['agent']} | {r['calls']} | {r['input']:,} | {r['cached']:,} | {r['output']:,} | "
                 f"{r['seconds']:.0f} | {r['cost']:.4f} |")
    p = a["uncached_prefill"]
    L += ["", f"## Uncached prefill (>=8k input, <=20% cached): {p['requests']} requests"]
    for k, v in sorted(p["by_agent"].items(), key=lambda kv: -kv[1]["uncached_tokens"]):
        L.append(f"- {k}: {v['requests']} requests, {v['uncached_tokens']:,} uncached tokens, {v['ttft_s']:.0f}s to first token")
    s = a["slow_first_token"]
    L += ["", f"## Slow first token (>=10s): {s['slow']}/{s['requests']} requests, {s['slow_seconds']}s total"]
    L += ["", "## Repeated tool calls (>=3 in one trace)"] + \
         [f"- x{r['times']} {r['call']} (trace {r['trace'][:8]})" for r in a["repeated_tool_calls"]] or ["- none"]
    L += ["", "## Failing tools"] + [f"- {r['tool']} / {r['error']}: {r['count']}" for r in a["failing_tools"]]
    L += ["", "## agent-task runs"] + [f"- {r['task']}: {r['status']}, {r['rounds']} round(s), {r['minutes']} min, "
                                         f"blocking by round {r['blocking_by_round']}" for r in a["agent_tasks"]]
    L += ["", "## agent-task time by phase"] + [f"- {r['phase']}: {r['count']}x, {r['seconds']:.0f}s" for r in a["phase_time"]]
    return "\n".join(L) + "\n"
