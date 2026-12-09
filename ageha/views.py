"""Japanese views of tasks for people: one-line status, approval summary, history, live progress.

Read-only: these functions only read task state, the event log and git; they never change anything.
"""

from __future__ import annotations

import json
import subprocess
import time
import unicodedata
from pathlib import Path

from agentkit import decide, events, store
from agentkit.store import Task

STATUS_JA = {"running": "実行中", "merged": "merge 済み", "needs_human": "承認待ち", "contract_rejected": "仕様の差し戻し",
             "escalated": "打ち切り", "error": "エラー", "discarded": "破棄"}
STOP_JA = {"not_fixed": "指摘が直らない", "no_progress": "指摘が減らない", "max_rounds": "ラウンドの上限", "timeout": "時間切れ",
           "output_cap": "出力の上限", "interrupted": "中断", "agent_error": "エージェントのエラー",
           "gate_failure": "merge の前提が崩れた", "contract_rejected": "仕様の差し戻し", "error": "エラー"}
EVENT_JA = {"task_started": "開始", "contract_reviewed": "仕様のレビュー", "contract_pinned": "仕様のレビューを省略（通過済み）",
            "implemented": "実装", "verified": "検証", "reviewed": "レビュー", "decided": "判断", "stopped": "停止",
            "merged": "merge", "needs_human": "承認待ち", "approved": "承認", "discarded": "破棄", "synced": "手元に反映",
            "imported": "過去の記録を取り込み"}


def ago(ts: float, now: float | None = None) -> str:
    s = max(0, int((now or time.time()) - ts))
    if s >= 3600:
        return f"{s // 3600}時間{s % 3600 // 60}分"
    return f"{s // 60}分{s % 60:02d}秒" if s >= 60 else f"{s}秒"


def assessment(t: Task) -> decide.Assessment:
    return decide.assess(t.status.value, t.stop_reason, t.rounds, store.pid_alive(t.pid))


def status_label(t: Task) -> str:
    label = STATUS_JA.get(t.status.value, t.status.value)
    if t.status.value == "running" and assessment(t).state == "stale":
        return "実行中（プロセスなし）"
    if t.stop_reason and t.stop_reason in STOP_JA and t.status.value in ("escalated", "error"):
        return f"{label}（{STOP_JA[t.stop_reason]}）"
    return label


def display_width(text: str) -> int:
    """Terminal columns the text takes: a full-width (W/F) character counts as 2, everything else as 1."""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def pad(text: str, width: int) -> str:
    """text followed by spaces up to width display columns; unchanged when it is already that wide or wider."""
    return text + " " * max(0, width - display_width(text))


def one_line(t: Task) -> str:
    return f"{pad(status_label(t), 32)}  {t.id}  {t.title[:60]}"


def _blocking(r: dict) -> int | None:
    return decide.blocking_count(r)


def round_line(r: dict) -> str:
    verify = "検証 OK" if r.get("verify_ok") else ("検証 失敗" if "verify_ok" in r else "検証なし")
    outcome = r.get("outcome") or "実行中"
    review = r.get("review") or {}
    if review:
        b = _blocking(r)
        verdict = "通過" if review.get("verdict") == "approve" else f"修正の依頼（重大 {b}件）"
        who = "・".join(review.get("reviewers", ["?"]))
        return f"ラウンド{r.get('round')}: {verify} / レビュー（{who}）{verdict}"
    return f"ラウンド{r.get('round')}: {verify} / {outcome}"


def diff_stat(t: Task) -> str:
    wt = Path(t.worktree)
    if not wt.is_dir():
        return ""
    p = subprocess.run(["git", "-C", str(wt), "diff", "--stat", f"{t.base_sha}...HEAD"], capture_output=True, text=True)
    return p.stdout.rstrip()


def approval_summary(t: Task) -> str:
    """What the user is about to approve, in Japanese (shown by `ageha approve`)."""
    lines = [f"■ {t.title}", f"  ID: {t.id}", f"  状態: {status_label(t)}"]
    if t.pr_url:
        lines.append(f"  PR: {t.pr_url}")
    if t.human_reasons:
        lines.append("  人の承認が必要な理由:")
        lines += [f"    - {x}" for x in t.human_reasons]
    if t.stop_reason == "gate_failure" or t.status.value == "escalated":
        lines.append(f"  注意: {t.message[:300]}")
    lines += ["  経過:"] + [f"    {round_line(r)}" for r in t.rounds]
    last = (t.rounds[-1].get("review") or {}) if t.rounds else {}
    open_blocking = [f for f in last.get("findings", []) if f.get("severity") == "blocking"]
    if open_blocking:
        lines.append("  残っている重大な指摘:")
        lines += [f"    - [{f.get('reviewer', 'claude')}] {f.get('summary', '')[:200]}" for f in open_blocking]
    stat = diff_stat(t)
    if stat:
        lines += ["  変更:"] + [f"    {x}" for x in stat.splitlines()[-12:]]
    if t.worktree and Path(t.worktree).is_dir():
        lines.append(f"  差分を見る: git -C {t.worktree} diff {t.base_sha[:12]}...HEAD")
    return "\n".join(lines)


def detail(t: Task) -> str:
    a = assessment(t)
    lines = [approval_summary(t), f"  次の手: {a.next_step_ja}"]
    if t.final_patch:
        lines.append(f"  保存した差分: {t.final_patch}")
    if a.blocking_trend:
        lines.append("  重大な指摘の推移: " + " → ".join(map(str, a.blocking_trend)))
    return "\n".join(lines)


def history(task_id: str) -> str:
    evs = events.for_task(task_id)
    if not evs:
        return f"{task_id} の出来事の記録はありません（出来事ログより前のタスクなら `ageha import` で取り込めます）。"
    start = evs[0].ts
    out = []
    for e in evs:
        p = e.payload
        extra = {
            "verified": lambda: f"{'OK' if p.get('ok') else '失敗'} ({p.get('summary')})",
            "reviewed": lambda: f"{p.get('verdict')}、重大 {p.get('blocking')}件",
            "decided": lambda: f"{p.get('action')}（{p.get('reason')}）",
            "stopped": lambda: f"{STOP_JA.get(p.get('reason'), p.get('reason'))}: {str(p.get('message'))[:160]}",
            "contract_reviewed": lambda: "通過" if p.get("agree") else f"差し戻し（{len(p.get('issues', []))}件）",
            "synced": lambda: str(p.get("outcome")),
            "implemented": lambda: f"ラウンド{p.get('round')}",
        }.get(e.type, lambda: "")()
        out.append(f"+{ago(start, e.ts):>8}  {EVENT_JA.get(e.type, e.type)}  {extra}".rstrip())
    return "\n".join(out)
