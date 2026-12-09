"""Japanese views of tasks for people: one-line status, approval summary, history, live progress.

Read-only: these functions only read task state, the event log and git; they never change anything.
"""

from __future__ import annotations

import json
import subprocess
import time
import unicodedata
from pathlib import Path

from agentkit import decide, events, registry, store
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
        who = "・".join(review.get("reviewers", ["claude"]))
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


# ---------------------------------------------------------------- live progress

def _implementer_name(t: Task) -> str:
    if t.implementer:
        return t.implementer
    try:
        return registry.primary("implement").name
    except SystemExit:
        return "?"


def implementer_activity(t: Task) -> str:
    """The implementer's last action, read from its live Claude Code transcript (written as it works)."""
    wt = t.worktree or ""
    agents = registry.load()
    agent = agents.get(_implementer_name(t))
    config_dir = agent.config_dir() if agent else None
    if not config_dir:
        return ""
    proj = config_dir / "projects" / wt.replace("/", "-").replace(".", "-")
    files = sorted(proj.glob("*.jsonl"), key=lambda f: f.stat().st_mtime) if proj.is_dir() else []
    if not files:
        return ""
    f, last = files[-1], ""
    for line in f.read_text(errors="replace").splitlines()[-200:]:
        try:
            m = json.loads(line).get("message") or {}
        except ValueError:
            continue
        if m.get("role") != "assistant" or not isinstance(m.get("content"), list):
            continue
        for c in m["content"]:
            if c.get("type") == "tool_use":
                i = c.get("input") or {}
                arg = i.get("file_path") or i.get("command") or i.get("pattern") or ""
                last = f"{c.get('name')} {str(arg).replace(wt + '/', '')[:70]}"
            elif c.get("type") == "thinking":
                last = "考え中"
    return f"実装担当（{_implementer_name(t)}）の最後の操作: {last or '—'}（{ago(f.stat().st_mtime)}前）"


def phase(t: Task) -> str:
    """Where a running task is. task.json is saved after each step, so a round still being implemented is not
    in it yet: the last saved round with an outcome means the next round is being implemented."""
    if not t.contract:
        return "① 仕様のレビュー中"
    if not t.rounds:
        return f"② ラウンド1: 実装担当（{_implementer_name(t)}）が実装中"
    last = t.rounds[-1]
    if "implementer_report" not in last:
        return f"② ラウンド{last.get('round')}: 実装担当（{_implementer_name(t)}）が実装中"
    if "outcome" not in last:
        return f"③ ラウンド{last.get('round')}: 検証とレビュー中"
    return f"② ラウンド{last.get('round', 0) + 1}: 実装担当（{_implementer_name(t)}）が実装中"


def progress(tasks: list[Task]) -> str:
    lines = [f"ageha 進捗  {time.strftime('%H:%M:%S')}  （Ctrl-C で終了）", ""]
    running = [t for t in tasks if t.status.value == "running" and assessment(t).state == "running"]
    stale = [t for t in tasks if t.status.value == "running" and assessment(t).state == "stale"]
    if not running:
        lines.append("実行中のタスクはありません。")
    for t in running:
        lines += [f"■ {t.title}", f"   ID: {t.id}   開始から {ago(t.created)}", "   今: " + phase(t)]
        act = implementer_activity(t)
        if act:
            lines.append("   " + act)
        lines += [f"   {round_line(r)}" for r in t.rounds if "review" in r or "verify_ok" in r]
        lines.append("")
    if stale:
        lines.append("止まったまま記録が残っているもの（`ageha status` で直ります）:")
        lines += [f"   {t.id}" for t in stale]
        lines.append("")
    waiting = [t for t in tasks if t.status.value == "needs_human"]
    if waiting:
        lines.append("承認待ち（`ageha approve`）:")
        lines += [f"   {t.id}  {t.pr_url or ''}" for t in waiting]
        lines.append("")
    done = [t for t in tasks if t.status.value != "running"][-6:]
    if done:
        lines.append("最近の結果:")
        lines += [f"   {one_line(t)}" for t in reversed(done)]
    return "\n".join(lines)
