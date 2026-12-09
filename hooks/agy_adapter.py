#!/usr/bin/env python3
"""Run a Claude Code-format hook (verify_gate.py, japanese_gate.py) under Antigravity CLI (agy).

    agy_adapter.py <hook.py>      (wired in ~/.gemini/config/hooks.json)  # model-name-ok: agy's own config dir

agy sends camelCase JSON (conversationId, cwd, transcriptPath, hookEventName, continuationActive) and reads
{"decision": "continue", "reason": ...} from a Stop hook to keep the agent going. Claude Code hooks expect
session_id / cwd / transcript_path / hook_event_name / stop_hook_active and answer {"decision": "block", ...}.
This translates both ways so one implementation of each gate serves every agent.

The last assistant message is not in agy's Stop payload; it is read from the transcript with
last_assistant_text() when the transcript format is recognized. When it is not, the Japanese gate sees no
text and lets the stop through (fail open, reported on stderr), never blocking on a guess.
Output with no agy equivalent (systemMessage) goes to stderr.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path


def last_assistant_text(transcript_path: str | None) -> str | None:
    """Best-effort: last assistant text from an agy transcript (JSON or JSONL with role/content records)."""
    if not transcript_path or not Path(transcript_path).is_file():
        return None
    raw = Path(transcript_path).read_text(encoding="utf-8", errors="replace")
    try:
        records = json.loads(raw)
        if isinstance(records, dict):
            records = records.get("messages") or records.get("steps") or []
    except json.JSONDecodeError:
        records = []
        for line in raw.splitlines():
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    for r in reversed(records if isinstance(records, list) else []):
        if not isinstance(r, dict):
            continue
        if r.get("source") == "MODEL":  # agy brain/<id>/.system_generated/logs/transcript.jsonl (verified 2026-12-08)
            if r.get("type") != "PLANNER_RESPONSE":
                continue
        else:
            role = r.get("role") or r.get("type") or (r.get("message") or {}).get("role")
            if role not in ("assistant", "model", "agent"):
                continue
        content = r.get("content", (r.get("message") or {}).get("content"))
        if isinstance(content, str) and content.strip():
            return content
        if isinstance(content, list):
            text = "\n".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") in ("text", None))
            if text.strip():
                return text
    return None


def to_claude(p: dict) -> dict:
    out = {"session_id": p.get("conversationId", ""), "cwd": p.get("cwd") or "",
           "transcript_path": p.get("transcriptPath"), "hook_event_name": p.get("hookEventName"),
           "stop_hook_active": bool(p.get("continuationActive"))}
    if out["hook_event_name"] == "Stop":
        text = last_assistant_text(p.get("transcriptPath"))
        if text is None:
            print("agy_adapter: could not read the last assistant message from the transcript", file=sys.stderr)
            text = ""
        out["last_assistant_message"] = text
    return out


def to_agy(event: str | None, out: dict | None) -> dict | None:
    if not out:
        return None
    if out.get("systemMessage"):
        print(out["systemMessage"], file=sys.stderr)
    if event == "Stop" and out.get("decision") == "block":
        return {"decision": "continue", "reason": out.get("reason", "")}
    return None


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: agy_adapter.py <hook.py>", file=sys.stderr)
        return 2
    payload = json.load(sys.stdin)
    claude_payload = to_claude(payload)
    p = subprocess.run([sys.executable, argv[1]], input=json.dumps(claude_payload), capture_output=True, text=True)
    if p.stderr:
        sys.stderr.write(p.stderr)
    out = json.loads(p.stdout) if p.stdout.strip() else None
    result = to_agy(claude_payload["hook_event_name"], out)
    if result:
        print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
