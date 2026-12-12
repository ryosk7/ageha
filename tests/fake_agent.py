#!/usr/bin/env python3
"""Stand-in for a claude-code model (implementer or judge) in agentkit tests.

Role comes from FAKE_ROLE (implement|claude). Script dir FAKE_DIR holds, per call number n (1-based, per kind):
  implement-<n>.sh            shell run in the cwd (the worktree) to simulate implementation
  contract-<n>.json      structured output for a contract review
  review-<n>.json        structured output for a code review
  intent-<n>.json        structured output for an intent review (default: proceed)
  architect-<n>.json     structured output for a spec amendment (default: an invalid one, which is refused)
  review-<n>.sh          optional shell run by the reviewer (e.g. to dirty the worktree)
  stream-wait            if present: print one assistant event, flush, then wait for stream-go (the test's signal)
Missing files: implement does nothing; contract agrees; review approves.
Output is Claude Code's `-p --output-format stream-json --verbose`: one JSON event per line, the result last.
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

d = Path(os.environ["FAKE_DIR"])
role = os.environ["FAKE_ROLE"]
args = sys.argv[1:]
def _kind() -> str:
    if role == "implement" or "--json-schema" not in args:  # a judge model taking the implementer over
        return "implement"
    schema = args[args.index("--json-schema") + 1]
    if '"agree"' in schema:
        return "contract"
    if '"answers"' in schema:
        return "architect"
    if '"proceed"' in schema:
        return "intent"
    if '"decision": {' in schema:  # the judge's property, not the review's basis value
        return "judge"
    if '"proposals"' in schema:
        return "propose"
    if '"claims"' in schema:
        return "council"
    if '"reply"' in schema and '"spec"' in schema:
        return "chief"
    return "review"


kind = _kind()
counter = d / f"count-{kind}"
with open(d / "count.lock", "a") as lock:  # parallel runs (ageha compete) must get distinct call numbers
    import fcntl
    fcntl.flock(lock, fcntl.LOCK_EX)
    n = int(counter.read_text()) + 1 if counter.exists() else 1
    counter.write_text(str(n))
if any(a.startswith("---") for a in args):
    sys.exit("fake agent: prompt leaked into argv")  # the real CLI rejects '---...' as an unknown option
if os.environ.get("AGENT_TO_AGENT") != "1":
    sys.exit("fake agent: AGENT_TO_AGENT not set (japanese_gate would judge pipeline output)")
prompt = sys.stdin.read()
(d / f"argv-{kind}-{n}.json").write_text(json.dumps(args))
(d / f"cwd-{kind}-{n}.txt").write_text(os.getcwd())
(d / f"traceparent-{kind}-{n}").write_text(os.environ.get("TRACEPARENT", ""))
(d / f"prompt-{kind}-{n}.txt").write_text(prompt)

print(json.dumps({"type": "system", "subtype": "init", "session_id": f"{kind}-session"}), flush=True)
if (d / "stream-wait").exists():
    print(json.dumps({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "Read", "input": {"file_path": "/w/a.txt", "limit": 5}}]}}), flush=True)
    deadline = time.monotonic() + 30
    while not (d / "stream-go").exists() and time.monotonic() < deadline:
        time.sleep(0.02)
structured = None
script = d / f"{kind}-{n}.sh"
if script.exists():
    subprocess.run(["sh", str(script)], check=True)
if kind == "contract":
    f = d / f"contract-{n}.json"
    structured = json.loads(f.read_text()) if f.exists() else {"agree": True, "issues": []}
elif kind == "architect":
    f = d / f"architect-{n}.json"
    structured = json.loads(f.read_text()) if f.exists() else {"allowed_paths": [], "body": "", "answers": []}
elif kind == "propose":
    f = d / f"propose-{n}.json"
    structured = json.loads(f.read_text()) if f.exists() else {"proposals": []}
elif kind == "council":
    f = d / f"council-{n}.json"
    structured = json.loads(f.read_text()) if f.exists() else {
        "answer": "claude answer", "claims": [{"claim": "c", "evidence": "none", "confidence": 0.5, "how_to_verify": "t"}]}
elif kind == "judge":
    f = d / f"judge-{n}.json"
    structured = json.loads(f.read_text()) if f.exists() else {
        "decision": "do X", "agreed": ["X helps"], "disputed": [], "confidence": 0.7}
elif kind == "intent":
    f = d / f"intent-{n}.json"
    structured = json.loads(f.read_text()) if f.exists() else {"verdict": "proceed", "reasons": []}
elif kind == "chief":
    f = d / f"chief-{n}.json"
    structured = json.loads(f.read_text()) if f.exists() else {"reply": f"chief reply {n}", "spec": None}
elif kind == "review":
    f = d / f"review-{n}.json"
    structured = json.loads(f.read_text()) if f.exists() else {"verdict": "approve", "findings": []}
override = d / f"{kind}-{n}.result.json"  # a whole CLI result, e.g. an API error such as the output-token cap
if override.exists():
    print(override.read_text())
    sys.exit(0)
print(json.dumps({"type": "result", "is_error": False, "session_id": f"{kind}-session",
                  "result": f"fake {kind} {n}", "structured_output": structured}))
