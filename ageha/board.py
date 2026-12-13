"""What the live views show, computed from a task and its event log (pure: no I/O, no rendering).

A task is a sequence of steps. Each `step` event starts one (contract, implement, verify, review, merge, ci); the
events after it say how it ended (verified ok or not, reviewed with or without blocking findings, merged, waiting
for a person, stopped). The views (ageha/tui.py) only draw what this module returns.
"""

from __future__ import annotations

import json
import os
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
    seq: int = 0    # order of a stream line within its process (0 for transcript actions)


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
            elif c.get("type") == "thinking":  # Claude's own models leave the text out; others keep it
                out.append(Action(ts, who, say("thinking…"), str(c.get("thinking") or "").strip()))
            elif c.get("type") == "text" and c.get("text", "").strip():
                out.append(Action(ts, who, "💬 " + c["text"].strip().splitlines()[0], c["text"].strip()))
    return out


# A runtime's stream file (agentkit/runtimes.py, "live stream of a headless call"): "#who\t<model>\n", then lines
# "ts\tseq\t<reduced json>\n". Only complete lines count. It is read from its head line and a bounded tail.

_STREAM_HEAD = 4096        # the most read for the "#who" line
_STREAM_BLOCK = 64 * 1024  # the tail is read backwards in blocks of this size


def _short(value, worktree: str) -> str:
    s = str(value)
    if worktree:
        s = s.replace(worktree + "/", "").replace(worktree, ".")
    return s.replace("\n", " ")


def _reply(ts: float, who: str, text, seq: int, strip: bool = True) -> Action:
    """A reply; `strip=False` keeps the text exactly as it is (joined agy deltas)."""
    t = str(text or "")
    t = t.strip() if strip else t
    return Action(ts, who, "💬 " + (t.splitlines() or [""])[0], t, seq)


def _stream_record(line: bytes, who: str, worktree: str):
    """One complete stream line (without its "\n") as ("delta", step key, text, ts, seq) for an agy reply delta,
    or ("acts", [Action, ...]) for anything else (an empty list for skipped or malformed lines)."""
    parts = line.split(b"\t", 2)
    if len(parts) != 3:
        return ("acts", [])
    try:
        ts, seq = float(parts[0]), int(parts[1])
        d = json.loads(parts[2].decode("utf-8"))  # invalid UTF-8 is invalid JSON (UnicodeDecodeError)
    except (ValueError, RecursionError):
        return ("acts", [])
    if not isinstance(d, dict):
        return ("acts", [])
    out: list[Action] = []
    msg, item, su = d.get("message"), d.get("item"), d.get("step_update")
    if d.get("type") == "assistant" and isinstance(msg, dict) and isinstance(msg.get("content"), list):
        for c in msg["content"]:
            if not isinstance(c, dict):
                continue
            if c.get("type") == "tool_use":
                i = c.get("input") if isinstance(c.get("input"), dict) else {}
                arg = i.get("file_path") or i.get("command") or i.get("pattern") or i.get("description") or ""
                out.append(Action(ts, who, f"{c.get('name')} {_short(arg, worktree)}".strip(), "", seq))
            elif c.get("type") == "thinking":
                out.append(Action(ts, who, say("thinking…"), str(c.get("thinking") or "").strip(), seq))
            elif c.get("type") == "text":
                out.append(_reply(ts, who, c.get("text"), seq))
    elif d.get("type") in ("item.started", "item.completed") and isinstance(item, dict):
        kind, started = item.get("type"), d.get("type") == "item.started"
        code = item.get("exit_code")
        if kind == "command_execution" and started:
            out.append(Action(ts, who, "$ " + _short(item.get("command") or "", worktree), "", seq))
        elif kind == "command_execution" and isinstance(code, int) and not isinstance(code, bool) and code != 0:
            out.append(Action(ts, who, f"$ {_short(item.get('command') or '', worktree)} (exit {code})", "", seq))
        elif kind == "file_change" and isinstance(item.get("changes"), list):
            paths = [_short(c["path"], worktree) for c in item["changes"] if isinstance(c, dict) and "path" in c]
            out.append(Action(ts, who, ("edit " + " ".join(paths)).strip(), "", seq))
        elif kind == "reasoning":
            out.append(Action(ts, who, say("thinking…"), str(item.get("text") or "").strip(), seq))
        elif kind == "agent_message" and not started:
            out.append(_reply(ts, who, item.get("text"), seq))
    elif d.get("event") == "step_update" and isinstance(su, dict):
        if su.get("step_type") == "agent_response" and isinstance(su.get("text_delta"), str):
            return ("delta", json.dumps(su.get("step_index"), sort_keys=True), su["text_delta"], ts, seq)
        if su.get("step_type") == "tool" and su.get("state") == "ACTIVE":
            info = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
            p = info.get("parameters") if isinstance(info.get("parameters"), dict) else {}
            arg = p.get("Path") or p.get("CommandLine") or p.get("Command") or p.get("Query") or p.get("Pattern") or ""
            out.append(Action(ts, who, f"{su.get('tool_name')} {_short(arg, worktree)}".strip(), "", seq))
    return ("acts", out)


class _Backward:
    """Stream records fed newest first. `done` holds the fully determined actions, newest first; the record fed
    last (with the agy delta group it belongs to) stays open, since lines before it may still change it."""

    def __init__(self, who: str):
        self.who = who
        self.done: list[Action] = []
        self.open = None  # ("acts", actions) or ["delta", key, [texts, newest first], ts, seq]

    def _close(self) -> None:
        if self.open is None:
            return
        if self.open[0] == "acts":
            self.done.extend(reversed(self.open[1]))
        elif text := "".join(reversed(self.open[2])):
            self.done.append(_reply(self.open[3], self.who, text, self.open[4], strip=False))
        self.open = None

    def feed(self, rec) -> None:
        if rec[0] == "delta" and self.open is not None and self.open[0] == "delta" and self.open[1] == rec[1]:
            self.open[2].append(rec[2])
            return
        self._close()
        self.open = ["delta", rec[1], [rec[2]], rec[3], rec[4]] if rec[0] == "delta" else rec

    def finish(self) -> None:
        self._close()


def stream_actions(path: Path, worktree: str, limit: int = 400) -> list[Action]:
    """The last `limit` actions of a runtime's stream file, oldest first, read from its head line and a tail that
    grows backwards only until `limit` actions are fully determined (or the head is reached)."""
    try:
        with open(path, "rb") as f:
            head = f.read(_STREAM_HEAD)
            nl = head.find(b"\n")
            if nl < 0 or not head.startswith(b"#who\t"):
                return []
            who = head[5:nl].decode("utf-8", errors="replace")
            start = nl + 1                 # the line right after "#who"
            pos = f.seek(0, os.SEEK_END)   # the region read so far is [pos, end of file)
            acc = _Backward(who)
            carry, fragment = b"", True    # carry: bytes from pos to the next "\n"; fragment: still the final one
            while pos > start and len(acc.done) < limit:
                n = min(_STREAM_BLOCK, pos - start)
                pos -= n
                cached = head[pos:pos + n]  # bytes the head read already holds are not read again
                f.seek(pos + len(cached))
                data = cached + f.read(n - len(cached)) + carry
                if fragment:
                    if b"\n" not in data:
                        carry = data
                        continue
                    data, fragment = data[:data.rindex(b"\n")], False
                lines = data.split(b"\n")
                carry = lines[0]
                for line in reversed(lines[1:]):
                    acc.feed(_stream_record(line, who, worktree))
            if pos <= start and not fragment:
                acc.feed(_stream_record(carry, who, worktree))
                acc.finish()
            elif pos <= start:
                acc.finish()
    except OSError:
        return []
    return list(reversed(acc.done[:limit]))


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
