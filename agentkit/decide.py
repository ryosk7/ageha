"""Decisions as pure functions of recorded facts (no I/O): what the loop does next, and how a task stands.

Exists because the implementer can loop without converging: on 2026-12-09 two tasks spent all rounds while the
reviewers' blocking findings went 14 -> 11 and 3 -> 4 -> 3. Stopping early saves a round and keeps the work.
"""

from __future__ import annotations

from dataclasses import dataclass

MERGE, NEXT_ROUND, STOP = "merge", "next_round", "stop"


@dataclass(frozen=True)
class Decision:
    action: str          # MERGE | NEXT_ROUND | STOP
    reason: str          # machine-readable: approved, max_rounds, no_progress, verify_failed, no_changes, ...
    detail: str = ""


def blocking_count(rnd: dict) -> int | None:
    """Blocking findings of a reviewed round; None when the round never reached review."""
    review = rnd.get("review")
    if not isinstance(review, dict):
        return None
    return sum(1 for f in review.get("findings", []) if f.get("severity") == "blocking")


def after_round(rounds: list[dict], max_rounds: int) -> Decision:
    """Called after each round. `rounds` are the task's rounds so far (the last one just finished)."""
    if not rounds:
        raise ValueError("after_round needs at least one round")
    last, n = rounds[-1], len(rounds)
    outcome = last.get("outcome")
    if outcome == "approve":
        return Decision(MERGE, "approved")
    reason = {"no changes": "no_changes", "verify failed": "verify_failed"}.get(outcome, "changes_requested")
    if n >= max_rounds:
        return Decision(STOP, "max_rounds", f"no clean review after {max_rounds} rounds")
    cur = blocking_count(last)
    prev = next((c for c in (blocking_count(r) for r in reversed(rounds[:-1])) if c is not None), None)
    if cur is None or not prev:
        return Decision(NEXT_ROUND, reason)
    statuses = [p.get("status") for p in (last.get("review") or {}).get("previous", [])]
    if statuses:
        # Reviewers said which earlier findings are fixed: progress is fixing them, even if the fix surfaced
        # something new (a count comparison stopped such a task on 2026-12-09). Stop only when none was fixed.
        if "fixed" in statuses:
            return Decision(NEXT_ROUND, reason)
        return Decision(STOP, "not_fixed", f"none of the {prev} blocking finding(s) of the previous round was fixed")
    if cur >= prev:  # reviewers gave no per-finding status: fall back to the count
        return Decision(STOP, "no_progress",
                        f"blocking findings did not decrease ({prev} -> {cur}); revise or split the spec")
    return Decision(NEXT_ROUND, reason)


def open_blocking(rnd: dict) -> list[dict]:
    return [f for f in (rnd.get("review") or {}).get("findings", []) if f.get("severity") == "blocking"]


# ---------------------------------------------------------------- overall assessment (for people)

NEXT_STEP_JA = {
    "running": "待つ（`ageha watch` で進捗を見られます）",
    "stale": "実行していたプロセスが消えています。`ageha status` で記録を直してから、差分を見て出し直すか破棄します",
    "needs_human": "`ageha approve` で内容を確認して承認するか、`ageha discard` で破棄します",
    "contract_rejected": "仕様を直して出し直します",
    "not_fixed": "前のラウンドの重大な指摘が1件も直らなかったので、指摘と仕様を見直して、新しいタスクとして出すか `ageha approve` で判断します",
    "no_progress": "指摘が減らなかったので、仕様を分割するか、入力の範囲を書き足して新しいタスクとして出します",
    "max_rounds": "残った指摘を読み、仕様を直して新しいタスクとして出すか、破棄します",
    "timeout": "時間切れです。保存した差分を見て、タスクを小さく分けて出し直します",
    "output_cap": "実装者の出力が上限を超えました。タスクを小さく分けて出し直します",
    "interrupted": "中断されました。保存した差分を見て、出し直すか破棄します",
    "agent_error": "エージェントのエラーです。ログを見て原因を直してから出し直します",
    "gate_failure": "merge の前提が崩れました（rebase の衝突など）。内容を見て承認し直すか、出し直します",
    "merged": "完了しています",
    "discarded": "破棄済みです",
    "error": "ログを見て原因を確かめます",
}


@dataclass(frozen=True)
class Assessment:
    state: str           # key of NEXT_STEP_JA
    next_step_ja: str
    rounds: int
    blocking_trend: tuple[int, ...]


def assess(status: str, stop_reason: str | None, rounds: list[dict], pid_alive: bool) -> Assessment:
    if status == "running":
        state = "running" if pid_alive else "stale"
    elif status in ("escalated", "error") and stop_reason:
        state = stop_reason if stop_reason in NEXT_STEP_JA else status
    else:
        state = status if status in NEXT_STEP_JA else "error"
    trend = tuple(c for c in (blocking_count(r) for r in rounds) if c is not None)
    return Assessment(state, NEXT_STEP_JA[state], len(rounds), trend)
