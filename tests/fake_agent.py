#!/usr/bin/env python3
"""Stand-in for claude / claude-qwen in agentkit tests.

Role comes from FAKE_ROLE (qwen|claude). Script dir FAKE_DIR holds, per call number n (1-based, per kind):
  qwen-<n>.sh            shell run in the cwd (the worktree) to simulate implementation
  contract-<n>.json      structured output for a contract review
  review-<n>.json        structured output for a code review
  review-<n>.sh          optional shell run by the reviewer (e.g. to dirty the worktree)
Missing files: qwen does nothing; contract agrees; review approves.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

d = Path(os.environ["FAKE_DIR"])
role = os.environ["FAKE_ROLE"]
args = sys.argv[1:]
kind = "qwen" if role == "qwen" else ("contract" if '"agree"' in args[args.index("--json-schema") + 1] else "review")
counter = d / f"count-{kind}"
n = int(counter.read_text()) + 1 if counter.exists() else 1
counter.write_text(str(n))
if any(a.startswith("---") for a in args):
    sys.exit("fake agent: prompt leaked into argv")  # the real CLI rejects '---...' as an unknown option
if os.environ.get("AGENT_TO_AGENT") != "1":
    sys.exit("fake agent: AGENT_TO_AGENT not set (japanese_gate would judge pipeline output)")
prompt = sys.stdin.read()
(d / f"argv-{kind}-{n}.json").write_text(json.dumps(args))
(d / f"traceparent-{kind}-{n}").write_text(os.environ.get("TRACEPARENT", ""))
(d / f"prompt-{kind}-{n}.txt").write_text(prompt)

structured = None
script = d / f"{kind}-{n}.sh"
if script.exists():
    subprocess.run(["sh", str(script)], check=True)
if kind == "contract":
    f = d / f"contract-{n}.json"
    structured = json.loads(f.read_text()) if f.exists() else {"agree": True, "issues": []}
elif kind == "review":
    f = d / f"review-{n}.json"
    structured = json.loads(f.read_text()) if f.exists() else {"verdict": "approve", "findings": []}
print(json.dumps({"type": "result", "is_error": False, "session_id": f"{kind}-session",
                  "result": f"fake {kind} {n}", "structured_output": structured}))
