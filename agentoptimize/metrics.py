"""Weekly harness metrics from a trace analysis (agenttrace.report.analyze) and from the event log.

Pure functions. Input domain: counts and token numbers from one week of traces (ordinary ints), durations as
ordinary floats. Pathological values (huge ints, NaN, int subclasses) are out of scope.
"""

from __future__ import annotations

from collections import Counter

TRACE_KEYS = ("llm_calls", "input_tokens", "cached_tokens", "uncached_prefill_requests",
              "slow_first_token_requests", "failing_tool_calls", "repeated_tool_calls")
TASK_KEYS = ("tasks", "merged", "needs_human", "escalated", "errors", "contract_rejected", "contract_pinned",
             "mean_rounds")
METRIC_KEYS = TRACE_KEYS + TASK_KEYS

LABEL_JA = {
    "llm_calls": "LLM の呼び出し", "input_tokens": "入力トークン", "cached_tokens": "キャッシュされた入力トークン",
    "uncached_prefill_requests": "キャッシュの効かない大きな要求", "slow_first_token_requests": "初回トークンが遅い要求",
    "failing_tool_calls": "失敗したツール呼び出し", "repeated_tool_calls": "同じツール呼び出しの繰り返し",
    "tasks": "タスク", "merged": "merge", "needs_human": "承認待ちになった", "escalated": "打ち切り",
    "errors": "エラー", "contract_rejected": "仕様の差し戻し", "contract_pinned": "仕様のレビューを省略",
    "mean_rounds": "平均ラウンド数",
}


def _int(d: dict, key: str, where: str) -> int:
    v = d.get(key) if isinstance(d, dict) else None
    if not isinstance(v, int) or isinstance(v, bool):
        raise ValueError(f"{where}.{key} must be an int, got {v!r}")
    return v


def _list(analysis: dict, key: str) -> list:
    v = analysis.get(key)
    if not isinstance(v, list):
        raise ValueError(f"analysis.{key} must be a list")
    return v


def trace_metrics(analysis: dict) -> dict:
    if not isinstance(analysis, dict):
        raise ValueError("analysis must be a dict")
    usage = _list(analysis, "usage_by_agent")
    failing = _list(analysis, "failing_tools")
    repeated = _list(analysis, "repeated_tool_calls")
    for key in ("uncached_prefill", "slow_first_token"):
        if not isinstance(analysis.get(key), dict):
            raise ValueError(f"analysis.{key} must be a dict")
    return {
        "llm_calls": sum(_int(r, "calls", "usage_by_agent[]") for r in usage),
        "input_tokens": sum(_int(r, "input", "usage_by_agent[]") for r in usage),
        "cached_tokens": sum(_int(r, "cached", "usage_by_agent[]") for r in usage),
        "uncached_prefill_requests": _int(analysis["uncached_prefill"], "requests", "uncached_prefill"),
        "slow_first_token_requests": _int(analysis["slow_first_token"], "slow", "slow_first_token"),
        "failing_tool_calls": sum(_int(r, "count", "failing_tools[]") for r in failing),
        "repeated_tool_calls": len(repeated),
    }


def task_metrics(finished: list[dict]) -> dict:
    """finished: one dict per task in the period: {"status", "stop_reason", "rounds", "pinned"}."""
    by = Counter(t.get("status") for t in finished)
    rounds = [t["rounds"] for t in finished if isinstance(t.get("rounds"), int) and t["rounds"] > 0]
    return {"tasks": len(finished), "merged": by["merged"], "needs_human": by["needs_human"],
            "escalated": by["escalated"], "errors": by["error"], "contract_rejected": by["contract_rejected"],
            "contract_pinned": sum(1 for t in finished if t.get("pinned")),
            "mean_rounds": round(sum(rounds) / len(rounds), 1) if rounds else None}


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def delta(cur: dict, prev: dict | None) -> dict:
    out = {}
    for k in METRIC_KEYS:
        c, p = cur.get(k), (prev or {}).get(k)
        if prev is None or not _num(c) or not _num(p):
            out[k] = {"abs": None, "pct": None}
            continue
        diff = c - p
        out[k] = {"abs": round(diff, 1) if isinstance(diff, float) else diff,
                  "pct": round(diff / p * 100, 1) if p else None}
    return out
