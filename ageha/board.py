"""What the live views show, computed from a task and its event log (pure: no I/O, no rendering).

A task is a sequence of steps. Each `step` event starts one (contract, implement, verify, review, merge, ci); the
events after it say how it ended (verified ok or not, reviewed with or without blocking findings, merged, waiting
for a person, stopped). The views (ageha/tui.py) only draw what this module returns.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from agentkit.events import Event
from agentkit.store import Task

DONE, ACTIVE, FAILED, WARN, PENDING = "done", "active", "failed", "warn", "pending"
NAME = {"contract": "仕様レビュー", "implement": "実装", "verify": "検証", "review": "レビュー", "merge": "merge",
        "ci": "CI", "carry": "載せ替え", "end": "完了"}
STOP_JA = {"not_fixed": "指摘が直らない", "no_progress": "指摘が減らない", "max_rounds": "ラウンドの上限", "timeout": "時間切れ",
           "output_cap": "出力の上限", "interrupted": "中断", "agent_error": "エージェントのエラー",
           "gate_failure": "merge の前提が崩れた", "contract_rejected": "仕様の差し戻し", "rebase_conflict": "main と衝突",
           "held": "選考待ち", "error": "エラー"}
ROUND_STEPS = ("implement", "verify", "review")


@dataclass
class Step:
    kind: str
    state: str
    start: float
    end: float | None = None
    round: int | None = None
    who: list[str] = field(default_factory=list)
    detail: str = ""

    @property
    def name(self) -> str:
        if self.kind == "end":
            return {DONE: "完了", WARN: "判断待ち", FAILED: "停止"}.get(self.state, "完了")
        return NAME.get(self.kind, self.kind) + (f" {self.round}" if self.round else "")


def timeline(t: Task, evs: list[Event]) -> list[Step]:
    steps: list[Step] = []
    prev = t.created

    def active() -> Step | None:
        return steps[-1] if steps and steps[-1].state == ACTIVE else None

    def ensure(kind: str, rnd: int | None) -> None:
        """Records from before `step` events (or a step whose start was not recorded): the step began when the
        previous event happened."""
        s = active()
        if not (s and s.kind == kind):
            if s:
                s.end, s.state = prev, DONE
            steps.append(Step(kind, ACTIVE, prev, round=rnd))

    def close(ts: float, state: str = DONE, detail: str = "") -> None:
        s = active()
        if s:
            s.end, s.state = ts, state
            s.detail = detail or s.detail

    for e in evs:
        p = e.payload
        if e.type == "step":
            close(e.ts)
            steps.append(Step(p.get("kind", "?"), ACTIVE, e.ts, round=p.get("round"), who=list(p.get("who") or [])))
        elif e.type == "contract_pinned":
            steps.append(Step("contract", DONE, e.ts, e.ts, detail="通過済みの仕様（再レビューなし）"))
        elif e.type == "contract_reviewed":
            ensure("contract", None)
            close(e.ts, DONE if p.get("agree") else FAILED,
                  "通過" if p.get("agree") else f"差し戻し: {'; '.join(p.get('issues') or [])[:120]}")
        elif e.type == "carried":
            conflicts = p.get("conflicts") or []
            steps.append(Step("carry", WARN if conflicts else DONE, e.ts, e.ts,
                              detail=f"衝突 {len(conflicts)} 件を実装担当が解く" if conflicts else "衝突なし"))
        elif e.type == "implemented":
            ensure("implement", p.get("round"))
            if not steps[-1].who and t.implementer:
                steps[-1].who = [t.implementer]
            close(e.ts)
        elif e.type == "verified":
            if not (steps and steps[-1].kind == "verify" and steps[-1].round == p.get("round")):
                ensure("verify", p.get("round"))
            s = steps[-1]
            if s:
                ok = p.get("ok")
                s.end = e.ts
                s.state = DONE if ok and s.state != FAILED else FAILED
                s.detail = f"{p.get('label')}: {p.get('summary')}" if not ok else (s.detail or f"{p.get('label')} OK")
        elif e.type == "reviewed":
            blocking = p.get("blocking") or 0
            missing = list((p.get("unavailable") or {}).keys())
            detail = "通過" if blocking == 0 else f"重大な指摘 {blocking} 件"
            if missing:
                detail += f"（使えなかった: {', '.join(missing)}）"
            ensure("review", p.get("round"))
            if not steps[-1].who:
                steps[-1].who = list(p.get("reviewers") or [])
            close(e.ts, DONE if blocking == 0 else WARN, detail)
        elif e.type == "merged":
            close(e.ts)
            steps.append(Step("end", DONE, e.ts, e.ts, detail=p.get("pr") or (p.get("commit") or "")[:8]))
        elif e.type == "needs_human":
            close(e.ts, WARN)
            steps.append(Step("end", WARN, e.ts, e.ts, detail="人の判断が必要: " + "; ".join(p.get("reasons") or [])[:160]))
        elif e.type == "stopped":
            reason = STOP_JA.get(p.get("reason", ""), p.get("reason", ""))
            close(e.ts, FAILED)
            steps.append(Step("end", FAILED, e.ts, e.ts, detail=reason))
        elif e.type == "discarded":
            close(e.ts, FAILED)
        prev = e.ts
    return steps


def upcoming(t: Task, steps: list[Step]) -> list[Step]:
    """The steps still ahead in the current round, for a running task (drawn as pending)."""
    if t.status.value != "running" or not steps:
        return []
    last = steps[-1]
    if last.kind in ROUND_STEPS:
        rest = list(ROUND_STEPS[ROUND_STEPS.index(last.kind) + 1:]) + ["merge"]
        return [Step(k, PENDING, last.start, round=last.round if k in ROUND_STEPS else None) for k in rest]
    if last.kind == "contract":
        return [Step(k, PENDING, last.start, round=1 if k in ROUND_STEPS else None) for k in (*ROUND_STEPS, "merge")]
    return []


def current_round(steps: list[Step]) -> int:
    return max((s.round or 0 for s in steps), default=0)


def open_findings(t: Task) -> list[dict]:
    """The blocking findings of the last review, newest round first."""
    for r in reversed(t.rounds):
        review = r.get("review")
        if review:
            return [f for f in review.get("findings", []) if f.get("severity") == "blocking"]
    return []


# ---------------------------------------------------------------- live agent activity

@dataclass(frozen=True)
class Action:
    ts: float
    who: str
    text: str


def transcript_actions(path: Path, who: str, worktree: str, limit: int = 400) -> list[Action]:
    """Tool calls and thinking from a Claude Code transcript (JSON lines, written as the agent works)."""
    out = []
    for line in path.read_text(errors="replace").splitlines()[-limit:]:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        m = d.get("message") or {}
        if m.get("role") != "assistant" or not isinstance(m.get("content"), list):
            continue
        ts = _ts(d.get("timestamp"))
        for c in m["content"]:
            if c.get("type") == "tool_use":
                i = c.get("input") or {}
                arg = i.get("file_path") or i.get("command") or i.get("pattern") or i.get("description") or ""
                arg = str(arg).replace(worktree + "/", "").replace(worktree, ".").replace("\n", " ")
                out.append(Action(ts, who, f"{c.get('name')} {arg}".strip()))
            elif c.get("type") == "thinking":
                out.append(Action(ts, who, "考え中…"))
            elif c.get("type") == "text" and c.get("text", "").strip():
                out.append(Action(ts, who, "💬 " + c["text"].strip().splitlines()[0]))
    return out


def _ts(value: str | None) -> float:
    if not value:
        return 0.0
    from datetime import datetime
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def project_dir(config_dir: Path, worktree: str) -> Path:
    """Claude Code keeps a project's transcripts under projects/<cwd with / and . replaced by ->."""
    return config_dir / "projects" / worktree.replace("/", "-").replace(".", "-")
