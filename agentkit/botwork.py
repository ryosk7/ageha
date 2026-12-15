"""Hired bots do the work they own (roadmap team/S14, D-0069, D-0054).

The manager hands a bot its oldest open issue of a kind it owns, or runs it on a due `daily`/`weekly` trigger. The
cast's architect answers as the bot (its AGENTS.md body is the system text) with one outcome from SCHEMA; this code,
not the model, closes, comments or queues. Model output never runs a command; logs and scratch lie under
store.ROOT/bots/<name>/<issue id or trigger>/, and a drafted spec goes through improve.queue_drafted's checks.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from . import agents, bots, fit, improve, issues, store, task

SCHEMA = {"type": "object", "additionalProperties": False, "required": ["outcome", "comment", "spec"],
          "properties": {"outcome": {"enum": ["done", "nothing", "needs_person", "spec"]},
                         "comment": {"type": "string"},
                         "spec": {"type": "string"}}}
ANSWER = ("Answer with the schema: done (finished; say what changed and the evidence), nothing, needs_person (say "
          "exactly what the person must decide or approve), or spec (one small spec in the repository's spec format).")
EVERY_S = {"daily": 86400.0, "weekly": 7 * 86400.0}


def _dir(bot: bots.Bot) -> Path:
    return store.ROOT / "bots" / bot.name


def _stamp(bot: bots.Bot, trigger: str) -> Path:
    return _dir(bot) / f"last_{trigger}"


def due(bot: bots.Bot, trigger: str, now: float) -> bool:
    """True when the bot's `daily` or `weekly` trigger has not run within its period."""
    try:
        last = float(_stamp(bot, trigger).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True
    return now - last >= EVERY_S[trigger]


def _write_stamp(bot: bots.Bot, trigger: str, now: float) -> None:
    f = _stamp(bot, trigger)
    f.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=f.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(repr(now))
        os.replace(tmp, f)
    except BaseException:
        os.unlink(tmp)
        raise


def _ask(bot: bots.Bot, model, repo: Path, prompt: str, work: Path, scratch: Path) -> dict:
    log = work / "architect.log"
    if bot.tools == "probe":
        return agents.judge_call(model, "architect", repo, prompt, SCHEMA, log, scratch, system=bot.instructions)
    s = fit.settings(model, "architect")
    reply = agents.call(model, agents.Request(prompt, repo, log, schema=SCHEMA, access="read",
                                              system=f"{bot.instructions}\n{agents.ENGLISH_REPLIES}",
                                              add_dirs=(scratch,), thinking_budget=s.thinking_budget,
                                              timeout_s=s.timeout_s))
    if not isinstance(reply.structured, dict):
        raise agents.AgentError(f"{model.name} returned no structured output; see {log}", "unavailable")
    return reply.structured


def run(bot: bots.Bot, repo: Path, now: float, issue: issues.Issue | None = None, trigger: str = "") -> str:
    """One run of `bot` on `issue` or on its scheduled `trigger`; one line of outcome. Until the model answers, the
    issue stays open and untaken and a trigger's stamp is not written, so a later sweep tries again."""
    try:
        model = task._available_cast().architect
    except fit.NoModel:
        model = None
    if model is None:
        return "no architect in service"
    work = _dir(bot) / (issue.id if issue else trigger)
    scratch = work / "scratch"
    scratch.mkdir(parents=True, exist_ok=True)
    head = improve.issue_text(issue) if issue else f"Scheduled run: {trigger}\n"
    try:
        answer = _ask(bot, model, repo, f"{head}\n{ANSWER}\n", work, scratch)
    except agents.AgentError as e:
        return f"model failed ({e.kind}): {issues.one_line(str(e))}"
    if issue is None:
        _write_stamp(bot, trigger, now)
    else:
        issues.take(issue.id, bot.name)
    outcome, comment = answer.get("outcome"), issues.one_line(str(answer.get("comment", "")))
    if outcome == "spec":
        line = improve.queue_drafted(str(answer.get("spec", "")), work, repo, dry_run=False)
    elif outcome == "done":
        line = f"done: {comment}"
    elif outcome == "nothing":
        line = f"nothing to do: {comment}"
    else:
        line = f"needs the person: {comment}"
    if issue is not None:
        if outcome == "done":
            issues.close(issue.id, bot.name, comment)
        elif outcome == "nothing":
            issues.close(issue.id, bot.name, line)
        else:
            issues.comment(issue.id, bot.name, line)
    return line
