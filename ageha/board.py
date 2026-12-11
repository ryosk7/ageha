"""What the live views show, computed from a task and its event log (pure: no I/O, no rendering).

A task is a sequence of steps. Each `step` event starts one (contract, implement, verify, review, merge, ci); the
events after it say how it ended (verified ok or not, reviewed with or without blocking findings, merged, waiting
for a person, stopped). The views (ageha/tui.py) only draw what this module returns.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path

from agentkit import panes
from agentkit.events import Event
from agentkit.store import Task
from agentkit.text import say

DONE, ACTIVE, FAILED, WARN, PENDING = "done", "active", "failed", "warn", "pending"


def stop_labels() -> dict[str, str]:
    """Labels of the stop reasons (built when shown, so they follow the current language)."""
    return {"not_fixed": say("findings not fixed"), "no_progress": say("no progress"),
            "max_rounds": say("runaway rail"), "spec_conflict": say("spec contradicts itself"),
            "timeout": say("timed out"), "output_cap": say("output limit"), "budget": say("token budget"),
            "interrupted": say("interrupted"), "agent_error": say("agent error"), "rate_limited": say("usage limit"),
            "gate_failure": say("merge gate failed"), "contract_rejected": say("spec returned"),
            "rebase_conflict": say("conflicts with main"), "held": say("waiting for selection"), "error": say("error")}


def stop_label(reason: str | None, default: str | None) -> str | None:
    """Label of a stop reason, or default when there is none."""
    return stop_labels().get(reason or "", default)


def step_label(kind: str) -> str:
    return {"contract": say("spec review"), "architect": say("spec amendment"), "implement": say("implement"), "verify": say("verify"),
            "review": say("review"), "merge": say("merge"), "ci": say("CI"), "carry": say("rebase"),
            "end": say("done")}.get(kind, kind)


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
            return {WARN: say("awaiting you"), FAILED: say("stopped")}.get(self.state, say("done"))
        return step_label(self.kind) + (f" {self.round}" if self.round else "")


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
            steps.append(Step("contract", DONE, e.ts, e.ts, detail=say("spec already passed (no re-review)")))
        elif e.type == "contract_reviewed":
            ensure("contract", None)
            close(e.ts, DONE if p.get("agree") else FAILED,
                  say("passed") if p.get("agree")
                  else say("returned: {issues}", issues="; ".join(p.get("issues") or [])[:120]))
        elif e.type == "carried":
            conflicts = p.get("conflicts") or []
            steps.append(Step("carry", WARN if conflicts else DONE, e.ts, e.ts,
                              detail=say("conflicts for the implementer to resolve: {n}", n=len(conflicts)) if conflicts
                              else say("no conflicts")))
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
            detail = say("passed") if blocking == 0 else say("blocking findings: {n}", n=blocking)
            if missing:
                detail += say(" (unavailable: {names})", names=", ".join(missing))
            ensure("review", p.get("round"))
            if not steps[-1].who:
                steps[-1].who = list(p.get("reviewers") or [])
            close(e.ts, DONE if blocking == 0 else WARN, detail)
        elif e.type == "merged":
            close(e.ts)
            steps.append(Step("end", DONE, e.ts, e.ts, detail=p.get("pr") or (p.get("commit") or "")[:8]))
        elif e.type == "needs_human":
            close(e.ts, WARN)
            reasons = "; ".join(p.get("reasons") or [])[:160]
            steps.append(Step("end", WARN, e.ts, e.ts, detail=say("needs a person: {reasons}", reasons=reasons)))
        elif e.type == "stopped":
            reason = stop_label(p.get("reason", ""), p.get("reason", ""))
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
    text: str       # one line
    body: str = ""  # the whole thought or message, for the detail view (empty for tool calls)
    seq: int = 0


def _shorten(value: object, worktree: str) -> str:
    text = str(value)
    if worktree:
        text = text.replace(worktree + "/", "").replace(worktree, ".")
    return text.replace("\n", " ")


def _claude_content_actions(content: list, ts: float, who: str, worktree: str, seq: int = 0) -> list[Action]:
    out: list[Action] = []
    for c in content:
        if not isinstance(c, dict):
            continue
        ctype = c.get("type")
        if ctype == "tool_use":
            i = c.get("input")
            if not isinstance(i, dict):
                i = {}
            arg = i.get("file_path") or i.get("command") or i.get("pattern") or i.get("description") or ""
            arg = _shorten(arg, worktree)
            name = str(c.get("name") or "").strip()
            if name:
                out.append(Action(ts, who, f"{name} {arg}".strip(), seq=seq))
        elif ctype == "thinking":  # Claude's own models leave the text out; others keep it
            out.append(Action(ts, who, say("thinking…"), str(c.get("thinking") or "").strip(), seq=seq))
        elif ctype == "text":
            txt = c.get("text")
            if isinstance(txt, str) and txt.strip():
                body = txt.strip()
                out.append(Action(ts, who, "💬 " + body.splitlines()[0], body, seq=seq))
    return out


def transcript_actions(path: Path, who: str, worktree: str, limit: int = 400) -> list[Action]:
    """Tool calls and thinking from a Claude Code transcript (JSON lines, written as the agent works)."""
    out: list[Action] = []
    for line in path.read_text(errors="replace").splitlines()[-limit:]:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        m = d.get("message") or {}
        if not isinstance(m, dict) or m.get("role") != "assistant" or not isinstance(m.get("content"), list):
            continue
        out += _claude_content_actions(m["content"], _ts(d.get("timestamp")), who, worktree)
    return out


def stream_actions(path: Path, worktree: str, limit: int = 400) -> list[Action]:
    """Actions from a headless call's `.stream` file (only complete `\\n`-terminated lines)."""
    if limit <= 0:
        return []
    try:
        raw = path.read_bytes()
    except OSError:
        return []
    # A later call on the same log path appends its `#who` line right after a fragment an earlier failed write
    # left: start such a line at its last `#who\t` (a data line never contains `#who\t`: its JSON escapes tabs),
    # so the fragment is dropped and the new call keeps its own name.
    complete = [line[line.rfind(b"#who\t"):] if line.rfind(b"#who\t") > 0 else line for line in raw.split(b"\n")[:-1]]
    if not complete:
        return []
    first = complete[0].decode("utf-8", "replace")
    if not first.startswith("#who\t"):
        return []
    who = first[len("#who\t"):].strip()
    if not who:
        return []

    out: list[Action] = []
    agy_step: tuple[object, list[str], float, int] | None = None

    def _flush_agy() -> None:
        nonlocal agy_step
        if agy_step is None:
            return
        _, chunks, last_ts, last_seq = agy_step
        agy_step = None
        joined = "".join(chunks).strip()
        if joined:
            out.append(Action(last_ts, who, "💬 " + joined.splitlines()[0], joined, seq=last_seq))

    for raw_line in complete[1:][-limit:]:
        line = raw_line.decode("utf-8", "replace")
        if line.startswith("#who\t"):
            nxt = line[len("#who\t"):].strip()
            if nxt:
                _flush_agy()
                who = nxt
            continue
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        try:
            ts = float(parts[0])
            seq = int(parts[1])
            d = json.loads(parts[2])
        except (ValueError, RecursionError):
            continue
        if not math.isfinite(ts) or not isinstance(d, dict):
            continue

        su = d.get("step_update") if d.get("event") == "step_update" else None
        is_agy_delta = (isinstance(su, dict) and su.get("step_type") == "agent_response"
                        and isinstance(su.get("text_delta"), str))
        if is_agy_delta:
            assert isinstance(su, dict)
            si = su.get("step_index")
            delta = su["text_delta"]
            if agy_step is not None and agy_step[0] == si:
                agy_step[1].append(delta)
                agy_step = (si, agy_step[1], ts, seq)
            else:
                _flush_agy()
                agy_step = (si, [delta], ts, seq)
            continue

        _flush_agy()

        etype = d.get("type")
        if etype == "assistant":
            m = d.get("message")
            if isinstance(m, dict) and isinstance(m.get("content"), list):
                out += _claude_content_actions(m["content"], ts, who, worktree, seq=seq)
            continue

        if etype in ("item.started", "item.completed") and isinstance(d.get("item"), dict):
            item = d["item"]
            itype = item.get("type")
            if itype == "command_execution":
                cmd = _shorten(item.get("command") or "", worktree).strip()
                if etype == "item.started":
                    out.append(Action(ts, who, f"$ {cmd}".strip(), seq=seq))
                else:
                    ec = item.get("exit_code")
                    if type(ec) is int and ec != 0:
                        out.append(Action(ts, who, f"$ {cmd} (exit {ec})".strip(), seq=seq))
            elif itype == "file_change":
                changes = item.get("changes")
                if isinstance(changes, list):
                    paths = [_shorten(ch["path"], worktree) for ch in changes
                             if isinstance(ch, dict) and ch.get("path")]
                    if paths:
                        out.append(Action(ts, who, "edit " + " ".join(paths), seq=seq))
            elif itype == "reasoning":
                out.append(Action(ts, who, say("thinking…"), str(item.get("text") or "").strip(), seq=seq))
            elif itype == "agent_message" and etype == "item.completed":
                txt = item.get("text")
                if isinstance(txt, str) and txt.strip():
                    body = txt.strip()
                    out.append(Action(ts, who, "💬 " + body.splitlines()[0], body, seq=seq))
            continue

        if isinstance(su, dict) and su.get("step_type") == "tool" and su.get("state") == "ACTIVE":
            tool_name = str(su.get("tool_name") or "").strip()
            ti = su.get("tool_info")
            params = ti.get("parameters") if isinstance(ti, dict) and isinstance(ti.get("parameters"), dict) else {}
            arg = ""
            for k in ("Path", "CommandLine", "Command", "Query", "Pattern"):
                if params.get(k):
                    arg = _shorten(params[k], worktree)
                    break
            if tool_name:
                out.append(Action(ts, who, f"{tool_name} {arg}".strip(), seq=seq))

    _flush_agy()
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
    return panes.project_dir(config_dir, worktree)
