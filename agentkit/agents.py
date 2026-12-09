"""Agent calls by role. Which agent takes a role comes from the registry (agents.json); commands are overridable
(AGENTKIT_IMPLEMENTER / AGENTKIT_CLAUDE) so tests can use fakes."""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import registry, tracing

CLAUDE = os.environ.get("AGENTKIT_CLAUDE", "claude")
REVIEW_MODEL = os.environ.get("AGENTKIT_REVIEW_MODEL")  # None = the user's default model
TIMEOUT_S = int(os.environ.get("AGENTKIT_AGENT_TIMEOUT", "3600"))


class AgentError(RuntimeError):
    """kind: "timeout" | "output_cap" (a single response hit the output-token cap) | "agent_error"."""

    def __init__(self, message: str, kind: str = "agent_error"):
        super().__init__(message)
        self.kind = kind


BRIEF_FILE = "AGENT_BRIEF.md"   # short, human-written project brief given to every agent (docs/ARCHITECTURE.md)
BRIEF_MAX_CHARS = 6000


# Explicit permissions for the implementer, so it never depends on its Claude Code config's interactive defaultMode
# (auto mode's client-side classifier ends 2027-01-15, and each check takes ~30 s). It works in an isolated
# worktree; these run the project's own build and test tooling, which is as powerful as `make verify` itself.
# --strict-mcp-config (both roles): pipeline agents use no MCP servers, and loading the user's MCP tool
# definitions cost ~78k extra tokens per reviewer request (measured 2026-12-09 via Langfuse: 86k -> 8k context,
# $0.35 -> $0.03 for a trivial reviewer call).
# --tools: load only the tools the implementer uses; the full Claude Code tool set is ~12k tokens of prefill
# per request on the local llama.cpp (measured 2026-12-09: 20k -> 8k context, ~13s -> ~5s for a trivial call).
# Skill stays so the implementer can read engineering-workflow.
IMPLEMENTER_TOOLS = "Read,Edit,Write,Glob,Grep,Bash,Skill"
IMPLEMENTER_PERMISSION_MODE = "acceptEdits"
IMPLEMENTER_ALLOWED_TOOLS = (
    "Read", "Edit", "Write", "Glob", "Grep",
    "Bash(make *)", "Bash(npm run *)", "Bash(npm test*)", "Bash(npx *)", "Bash(node *)",
    "Bash(python3 *)", "Bash(python *)", "Bash(pytest*)", "Bash(go test*)", "Bash(go build*)", "Bash(go vet*)",
    "Bash(cargo test*)", "Bash(cargo build*)", "Bash(cargo check*)",
    "Bash(ls*)", "Bash(cat *)", "Bash(head *)", "Bash(tail *)", "Bash(wc *)", "Bash(grep *)", "Bash(rg *)",
    "Bash(find *)", "Bash(git status*)", "Bash(git diff*)", "Bash(git log*)", "Bash(git show*)",
)

IMPLEMENTER_PROMPT = """You are the implementer in an automated pipeline. The orchestrator wrote the spec; an independent
reviewer will adversarially review your diff and deterministic checks gate the merge.
- Implement exactly the spec, only in files matching its allowed_paths. Do not widen scope.
- Add tests for new behaviour. Never delete, weaken or skip existing tests; never touch lint/type/CI config or
  the verification entrypoint (such changes are routed to a human and block auto-merge).
- Run the project's verification (`make verify` or as the spec says) and fix failures properly.
- Do not commit, push, create branches or touch files outside the current directory; the pipeline commits.
- If the spec is ambiguous, do the safe minimal thing and state the question in your report.
- End with: files changed, verification run and result, open questions, Status."""

REVIEWER_ROLE = """ROLE OVERRIDE: you are the independent REVIEWER in agent-task, not the orchestrator. This instruction takes
precedence over any role file in CLAUDE.md. Do not delegate, do not call agent-task, ageha or another agent, and do not edit
files in the repository. You have no stake in the work; your job is to find what is wrong with it."""

CONTRACT_PROMPT = """{brief}Review this task spec BEFORE implementation (a "sprint contract"). Approve only if an implementer with no
other context could build it and a reviewer could objectively verify it:
- goal and expected behaviour are unambiguous
- acceptance criteria are concrete and checkable (inputs -> outputs, commands to run)
- error cases / boundaries are specified where relevant
- allowed_paths cover the files that must change (including tests) and nothing unnecessary
- it does not require changing verification/lint/CI config unless that is the explicit goal
Read the repository as needed to check paths and feasibility.
Use a blocking kind only when a named acceptance criterion or required behaviour cannot be verified as written
("untestable"), contradicts another ("contradictory"), a requirement needed for the stated Goal is missing
("missing_for_goal"), or the spec asks for something unsafe ("unsafe"); "criterion" quotes or names it.
Everything else, including extra edge cases and wording, is "advice" (non-blocking; it is passed to the
implementer, which may ignore it).

SPEC:
{spec}"""

REVIEW_PROMPT = """{brief}Adversarially review the implementation of the spec below. Assume it is wrong until evidence says otherwise.
The deterministic checks (`{verify}`) already pass; look for what they miss.
- Read the full diff (`git diff {base}...HEAD`) and the surrounding code.
- Check every acceptance criterion against actual behaviour: run the code, try boundary and hostile inputs, and run
  the tests. Put any probe scripts or extra tests ONLY under {scratch} (never inside the repository).
- Look for: spec mismatches, missing error handling, regressions, tests that are tautological or do not exercise
  the behaviour, scope creep, unsafe patterns, and anti-patterns future agents would copy.
- Do not approve on reasoning alone; cite evidence (command + observed output, or file:line).
basis: what the finding violates - "acceptance-criterion", "spec" (behaviour the spec states), "regression"
(breaks existing behaviour or tests), "security", or "out-of-spec" (a case or quality the spec does not address).
severity: "blocking" = must be fixed before merge; "minor" = worth noting, does not block. Only a violation of
the spec, a regression or a security problem may block; an "out-of-spec" finding is always minor (suggest a
spec change instead), because demanding unspecified behaviour pushes the implementer into scope creep.
A blocking finding needs a realistic failure: an input inside the spec's input domain (as a real caller would
send it) and the wrong result it produces. Put that in "reproduction" (a command or a call and its observed
output). Inputs the spec declares out of scope, pathological values no real caller produces (huge ints,
overridden __eq__, NaN where the source cannot produce it), style and taste are minor; leave "reproduction"
empty for minor findings. Without a reproduction a blocking finding is downgraded to minor automatically.
category: a short kebab-case class of the problem (e.g. missing-edge-case, weak-test, scope-creep) used to find
recurring problems that should become lint rules or tests.
verdict: "approve" only if there are no blocking findings.

SPEC:
{spec}"""

FINDING = {"type": "object", "additionalProperties": False,
           "required": ["severity", "basis", "category", "summary", "evidence", "reproduction"],
           "properties": {"severity": {"enum": ["blocking", "minor"]},
                          "basis": {"enum": ["acceptance-criterion", "spec", "regression", "security", "out-of-spec"]},
                          "category": {"type": "string"},
                          "summary": {"type": "string"}, "evidence": {"type": "string"},
                          "reproduction": {"type": "string"}}}
CONTRACT_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["agree", "issues"],
                   "properties": {"agree": {"type": "boolean"},
                                  "issues": {"type": "array", "items": {
                                      "type": "object", "additionalProperties": False,
                                      "required": ["kind", "criterion", "detail"],
                                      "properties": {"kind": {"enum": ["untestable", "contradictory", "missing_for_goal",
                                                                        "unsafe", "advice"]},
                                                      "criterion": {"type": "string"},
                                                      "detail": {"type": "string"}}}}}}
PREVIOUS = {"type": "object", "additionalProperties": False, "required": ["number", "status", "evidence"],
            "properties": {"number": {"type": "integer"}, "status": {"enum": ["fixed", "not_fixed"]},
                           "evidence": {"type": "string"}}}
REVIEW_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["verdict", "findings", "previous"],
                 "properties": {"verdict": {"enum": ["approve", "request_changes"]},
                                "findings": {"type": "array", "items": FINDING},
                                "previous": {"type": "array", "items": PREVIOUS}}}

FOLLOW_UP = """

THIS IS A FOLLOW-UP REVIEW (round {round}). The implementer was asked to fix these blocking findings from the
previous round:
{previous}
1. For each numbered finding, report in "previous" whether it is now fixed (run the reproduction again; cite the
   result as evidence).
2. New blocking findings are allowed only for (a) a regression introduced by the changes since the previous round
   (`git diff {prev_head}..HEAD`), or (b) an acceptance criterion that is still not met. Do not re-explore code
   that did not change for fresh edge cases: the review has to converge, not restart."""


def follow_up_section(round_no: int, previous: list[dict], prev_head: str) -> str:
    """Narrowing for rounds >= 2: check the previous blocking findings and the new diff, nothing else."""
    if not previous:
        return ""
    listed = "\n".join(f"{i}. [{f.get('reviewer', 'claude')}] {f.get('summary', '')} (reproduction: "
                       f"{f.get('reproduction', '')})" for i, f in enumerate(previous, 1))
    return FOLLOW_UP.format(round=round_no, previous=listed, prev_head=prev_head)


@dataclass(frozen=True)
class Reply:
    session_id: str | None
    text: str
    structured: dict | None
    log: str
    usage: dict | None = None


def child_env() -> dict:
    """AGENT_TO_AGENT: agent-to-agent traffic may be English (exempts japanese_gate).
    TRACEPARENT: a child CLI nests its OTel spans under the current agent-task span."""
    env = {**os.environ, "AGENT_TO_AGENT": "1"}
    env.pop("TRACEPARENT", None)
    if tp := tracing.traceparent():
        env["TRACEPARENT"] = tp
    return env


def _run(cmd: list[str], prompt: str, cwd: Path, log_path: Path) -> Reply:
    """Prompts go on stdin, never argv: a spec starts with '---', which the CLI would parse as an option."""
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, input=prompt, timeout=TIMEOUT_S,
                           env=child_env())
    except subprocess.TimeoutExpired as e:
        raise AgentError(f"{cmd[0]} timed out after {TIMEOUT_S}s", "timeout") from e
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(f"$ {' '.join(cmd[:2])} ... (prompt on stdin)\n--- prompt\n{prompt}\n--- stdout\n{p.stdout}\n--- stderr\n{p.stderr}")
    lines = [line for line in p.stdout.strip().splitlines() if line.startswith("{")]
    if not lines:
        raise AgentError(f"{cmd[0]} exited {p.returncode} without a JSON result; see {log_path}")
    try:
        d = json.loads(lines[-1])
    except json.JSONDecodeError as e:
        raise AgentError(f"{cmd[0]} printed invalid JSON; see {log_path}") from e
    if d.get("is_error"):
        text = str(d.get("result"))
        kind = "output_cap" if "output token maximum" in text or "max_output_tokens" in text else "agent_error"
        raise AgentError(f"{cmd[0]} reported an error: {text[:500]}; see {log_path}", kind)
    usage = {k: d.get(k) for k in ("usage", "total_cost_usd", "duration_ms", "duration_api_ms", "num_turns")}
    tracing.annotate(**tracing.usage_attrs(usage), **tracing.metadata(agent_session=d.get("session_id")))
    return Reply(d.get("session_id"), d.get("result") or "", d.get("structured_output"), str(log_path), usage)


def implementer() -> registry.Agent:
    agent = registry.primary("implement")
    if agent.runtime != "claude-code":
        raise AgentError(f"implementer {agent.name} has runtime {agent.runtime!r}; only claude-code is supported")
    return agent


def implement(worktree: Path, prompt: str, log_path: Path, resume: str | None = None) -> Reply:
    cmd = [implementer().command(), "-p", "--output-format", "json", "--strict-mcp-config", "--tools", IMPLEMENTER_TOOLS,
           "--append-system-prompt", IMPLEMENTER_PROMPT,
           "--permission-mode", IMPLEMENTER_PERMISSION_MODE, "--allowedTools", ",".join(IMPLEMENTER_ALLOWED_TOOLS)]
    if resume:
        cmd += ["--resume", resume]
    return _run(cmd, prompt, worktree, log_path)


def _review(worktree: Path, prompt: str, schema: dict, log_path: Path, scratch: Path) -> dict:
    cmd = [CLAUDE, "-p", "--output-format", "json", "--strict-mcp-config", "--json-schema", json.dumps(schema),
           "--append-system-prompt", REVIEWER_ROLE,
           "--tools", "Bash,Read,Grep,Glob", "--allowedTools", "Bash,Read,Grep,Glob", "--add-dir", str(scratch)]
    if REVIEW_MODEL:
        cmd += ["--model", REVIEW_MODEL]
    reply = _run(cmd, prompt, worktree, log_path)
    if not isinstance(reply.structured, dict):
        raise AgentError(f"reviewer returned no structured output; see {log_path}")
    return reply.structured


def brief_section(brief: str | None) -> str:
    """The project brief as a prompt preamble ("" when the repository has none)."""
    if not brief or not brief.strip():
        return ""
    text = brief.strip()[:BRIEF_MAX_CHARS]
    return f"PROJECT BRIEF (what this project values; from {BRIEF_FILE}):\n{text}\n\n"


def review_contract(worktree: Path, spec_text: str, log_path: Path, scratch: Path, brief: str | None = None) -> dict:
    prompt = CONTRACT_PROMPT.format(brief=brief_section(brief), spec=spec_text)
    return normalize_contract(_review(worktree, prompt, CONTRACT_SCHEMA, log_path, scratch))


def code_review_prompt(spec_text: str, base: str, verify_label: str, scratch: Path, brief: str | None = None,
                       follow_up: str = "") -> str:
    return REVIEW_PROMPT.format(brief=brief_section(brief), spec=spec_text, base=base, verify=verify_label,
                                scratch=scratch) + follow_up


def review_code(worktree: Path, spec_text: str, base: str, verify_label: str, log_path: Path, scratch: Path,
                brief: str | None = None, follow_up: str = "") -> dict:
    prompt = code_review_prompt(spec_text, base, verify_label, scratch, brief, follow_up)
    return normalize_review(_review(worktree, prompt, REVIEW_SCHEMA, log_path, scratch))


def _issue_field(item: dict, key: str) -> str:
    # per spec: str(x).strip() when the key is present (so null renders as "None"), "" when absent
    return str(item[key]).strip() if key in item else ""


def normalize_contract(result: dict) -> dict:
    """Enforce what the schema cannot express: only a named defect in an acceptance criterion blocks.
    A blocking kind without a named criterion, or an advice kind, becomes non-blocking advice; a bare
    string (legacy shape) still blocks. The model's own `agree` is ignored."""
    blocking, advice = [], []
    issues = result.get("issues")
    for item in issues if isinstance(issues, list) else []:
        if isinstance(item, str):
            blocking.append(item)
        elif isinstance(item, dict):
            rendered = f"{_issue_field(item, 'kind')}: {_issue_field(item, 'criterion')}: {_issue_field(item, 'detail')}"
            (blocking if _issue_field(item, "kind") != "advice" and _issue_field(item, "criterion") else advice).append(rendered)
    return {"agree": not blocking, "issues": blocking, "advice": advice}


def normalize_review(result: dict) -> dict:
    """Enforce what the schema cannot express, identically for every reviewer:
    an out-of-spec finding never blocks, a blocking finding needs a reproduction, and a blocking finding
    forces request_changes."""
    def calibrated(f: dict) -> dict:
        if f.get("severity") != "blocking":
            return f
        if f.get("basis") == "out-of-spec":
            return {**f, "severity": "minor", "downgraded": "out-of-spec cannot block"}
        if not str(f.get("reproduction") or "").strip():
            return {**f, "severity": "minor", "downgraded": "blocking needs a reproduction"}
        return f
    findings = [calibrated(f) for f in result["findings"]]
    previous = [p for p in result.get("previous") or [] if isinstance(p, dict) and p.get("status") in ("fixed", "not_fixed")]
    verdict = result["verdict"]
    if any(f["severity"] == "blocking" for f in findings):
        verdict = "request_changes"
    elif verdict == "request_changes" and any(f.get("downgraded") for f in findings):
        verdict = "approve"  # its only blocking objections were out-of-spec
    return {**result, "verdict": verdict, "findings": findings, "previous": previous}
