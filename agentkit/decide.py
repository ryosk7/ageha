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
    if cur is not None and prev is not None and cur >= prev:
        return Decision(STOP, "no_progress",
                        f"blocking findings did not decrease ({prev} -> {cur}); revise or split the spec")
    return Decision(NEXT_ROUND, reason)


# ---------------------------------------------------------------- overall assessment (for people)

NEXT_STEP_JA = {
    "running": "待つ（`ageha watch` で進捗を見られます）",
    "stale": "実行していたプロセスが消えています。`ageha status` で記録を直してから、差分を見て出し直すか破棄します",
    "needs_human": "`ageha approve` で内容を確認して承認するか、`ageha discard` で破棄します",
    "contract_rejected": "仕様を直して出し直します",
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
