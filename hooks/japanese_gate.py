#!/usr/bin/env python3
"""Claude Code hook: everything addressed to the user (reports, questions, proposals) must be in Japanese.

* Stop:       the final assistant message of the turn (the report / proposal / question in prose)
* PreToolUse: AskUserQuestion (questions and options) and ExitPlanMode (the proposed plan)

A text counts as Japanese when, after removing code blocks, inline code, URLs and paths, Japanese
characters make up at least JP_RATIO of the letters. Calibrated on this machine's transcripts (2026-12-08):
Japanese replies scored 0.56-1.00, English replies 0.00. Texts with fewer than MIN_LETTERS letters are
not judged (e.g. a bare command or a number).

Not judged: agent-to-agent traffic (AGENT_TO_AGENT=1), which the user allows in English. agent-task sets
it for the implementer and the reviewers; an agent calling another directly sets it on the command line. Stop blocks at most once per turn (stop_hook_active) so it can never loop.
"""

from __future__ import annotations

import json
import re
import sys

JP_RATIO = 0.3
MIN_LETTERS = 20
JP = re.compile("[\u3040-\u30ff\u3400-\u9fff\uff66-\uff9f]")  # kana, kanji, half-width kana
LATIN = re.compile(r"[A-Za-z]")
NOISE = (re.compile(r"```.*?```", re.S), re.compile(r"`[^`\n]*`"), re.compile(r"https?://\S+"),
         re.compile(r"\S*[/\\]\S*"))

def is_japanese(text: str) -> bool:
    for pattern in NOISE:
        text = pattern.sub(" ", text)
    jp, latin = len(JP.findall(text)), len(LATIN.findall(text))
    if jp + latin < MIN_LETTERS:
        return True
    return jp / (jp + latin) >= JP_RATIO


def last_assistant_text(transcript_path: str) -> str:
    """Text of the last assistant message that has text, from a Claude Code JSONL transcript."""
    last = ""
    with open(transcript_path, encoding="utf-8") as f:
        for line in f:
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if d.get("type") != "assistant":
                continue
            content = (d.get("message") or {}).get("content") or []
            texts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
            if any(t.strip() for t in texts):
                last = "\n".join(texts)
    return last


def tool_text(tool: str, inp: dict) -> str:
    if tool == "AskUserQuestion":
        parts = []
        for q in inp.get("questions") or []:
            parts.append(q.get("question", ""))
            parts += [f"{o.get('label', '')} {o.get('description', '')}" for o in q.get("options") or []]
        return "\n".join(parts)
    if tool == "ExitPlanMode":
        return inp.get("plan", "")
    return ""


def reason(what: str) -> str:
    return (f"Reports, questions and proposals to the user must be in Japanese (hook: japanese_gate). Rewrite {what} "
            "in Japanese. Code, commands, paths, identifiers and proper nouns may stay as they are.")


def decide(payload: dict, env: dict) -> dict | None:
    if env.get("AGENT_TO_AGENT") == "1":
        return None
    event = payload.get("hook_event_name")
    if event == "PreToolUse":
        tool = payload.get("tool_name", "")
        text = tool_text(tool, payload.get("tool_input") or {})
        if text and not is_japanese(text):
            what = "the question and its options" if tool == "AskUserQuestion" else "the plan (proposal)"
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                           "permissionDecisionReason": reason(what)}}
        return None
    if event == "Stop":
        if payload.get("stop_hook_active"):
            return None
        text = payload.get("last_assistant_message")
        if not isinstance(text, str):
            path = payload.get("transcript_path")
            text = last_assistant_text(path) if path else ""
        if text and not is_japanese(text):
            return {"decision": "block", "reason": reason("the last report (the whole final message)")}
    return None


def main() -> int:
    import os
    try:
        out = decide(json.load(sys.stdin), dict(os.environ))
    except Exception as e:  # a broken gate must be visible, not silently open
        out = {"systemMessage": f"japanese gate hook error ({type(e).__name__}): {e}"}
    if out:
        print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
