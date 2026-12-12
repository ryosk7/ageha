#!/usr/bin/env python3
"""Stand-in for codex / agy as extra reviewers in agentkit tests.

FAKE_VENDOR=codex|agy. Per call number n, FAKE_DIR may hold:
  <vendor>-review-<n>.json   the review to return (default: approve, no findings)
  <vendor>-review-<n>.sh     shell run in the reviewer's cwd first
  <vendor>-architect-<n>.json  the spec amendment to return when asked as the architect (default: an invalid one,
                             empty allowed_paths, so the amendment is refused)
  <vendor>-fail              exit 1 (e.g. not logged in)
  <vendor>-limit             fail as the real CLI does at its usage limit (its text: the file's content)
  <vendor>-stream-wait       print one event, flush, then wait for <vendor>-stream-go (the test's signal)
Output is each CLI's streaming JSONL (codex `exec --json`, agy `--output-format stream-json`).
Records argv, cwd and prompt as <vendor>-argv-<n>.json / <vendor>-cwd-<n> / <vendor>-prompt-<n>.txt.
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

d, vendor, args = Path(os.environ["FAKE_DIR"]), os.environ["FAKE_VENDOR"], sys.argv[1:]
counter = d / f"count-{vendor}"
n = int(counter.read_text()) + 1 if counter.exists() else 1
counter.write_text(str(n))
if os.environ.get("AGENT_TO_AGENT") != "1":
    sys.exit("fake vendor: AGENT_TO_AGENT not set")
if any(a.startswith("---") for a in args):  # -p=--- (attached) is fine
    sys.exit("fake vendor: prompt leaked into argv")
(d / f"{vendor}-argv-{n}.json").write_text(json.dumps(args))
(d / f"{vendor}-cwd-{n}").write_text(os.getcwd())
if vendor == "agy":  # real agy: -p needs its value attached; it does not read stdin
    attached = [a for a in args if a.startswith("-p=")]
    if "-p" in args or len(attached) != 1:
        sys.exit("fake agy: -p must carry the prompt as -p=<prompt>")
    prompt = attached[0][3:]
else:
    prompt = sys.stdin.read()
(d / f"{vendor}-prompt-{n}.txt").write_text(prompt)


def agy_result(result: dict) -> None:
    print(json.dumps({"event": "result", "result": result}))


if (d / f"{vendor}-stream-wait").exists():
    if vendor == "codex":
        print(json.dumps({"type": "item.started", "item": {
            "type": "command_execution", "command": "/bin/bash -lc 'cat a.txt'", "aggregated_output": "",
            "exit_code": None, "status": "in_progress"}}), flush=True)
    else:
        print(json.dumps({"event": "step_update", "step_update": {
            "step_index": 2, "state": "ACTIVE", "step_type": "tool", "tool_name": "read_file",
            "tool_info": {"name": "read_file", "parameters": {"Path": "/w/a.txt", "Limit": 5}}}}), flush=True)
    deadline = time.monotonic() + 30
    while not (d / f"{vendor}-stream-go").exists() and time.monotonic() < deadline:
        time.sleep(0.02)
if (d / f"{vendor}-fail").exists():
    sys.exit("fake vendor: not logged in")
if (d / f"{vendor}-limit").exists():
    msg = (d / f"{vendor}-limit").read_text() or "You've hit your usage limit. Try again at 2:12 PM."
    if vendor == "codex":  # the cause is in the JSON events; stderr holds an unrelated warning
        print(json.dumps({"type": "error", "message": msg}))
        print(json.dumps({"type": "turn.failed", "error": {"message": msg}}))
        sys.stderr.write("WARNING: This thread is configured to ask a human for approval.\n")
        sys.exit(1)
    agy_result({"conversation_id": "c", "status": "ERROR", "error": msg})
    sys.exit(0)
if (d / f"{vendor}-review-{n}.sh").exists():
    subprocess.run(["sh", str(d / f"{vendor}-review-{n}.sh")], check=True)
if "member of a council" in prompt:  # ageha council: an independent answer
    f = d / f"{vendor}-council-{n}.json"
    review = json.loads(f.read_text()) if f.exists() else {
        "answer": f"{vendor} answer", "claims": [{"claim": f"{vendor} claim", "evidence": "none",
                                                  "confidence": 0.5, "how_to_verify": "test"}]}
elif "you are the ARCHITECT in agent-task" in prompt:  # the architect (lifecycle/S1)
    f = d / f"{vendor}-architect-{n}.json"
    review = json.loads(f.read_text()) if f.exists() else {"allowed_paths": [], "body": "", "answers": []}
else:
    f = d / f"{vendor}-review-{n}.json"
    review = json.loads(f.read_text()) if f.exists() else {"verdict": "approve", "findings": []}
if vendor == "codex":
    Path(args[args.index("-o") + 1]).write_text(json.dumps(review))
else:
    print(json.dumps({"event": "init", "conversation_id": "c"}))
    agy_result({"conversation_id": "c", "status": "SUCCESS", "response": json.dumps(review),
                "structured_output": review})
