"""Connections: one adapter per runtime turns a Request into a call of that runtime's CLI.

The rest of the harness says what it needs (a prompt, a schema, how much access, a thinking cap) and gets a
Reply; which CLI, flags and environment that takes is decided here and only here. Adding a runtime means one
function in RUNTIMES.

Access levels: "read" (read files; web search when web=True), "probe" (also run commands; writes belong in the
scratch directory), "edit" (the implementer: edit files and run the project's own tooling).
Prompts go on stdin (or, for agy, as the attached -p= value), never as a separate argv word: a spec starts with
'---', which a CLI would parse as an option.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import panes, tracing
from .registry import Model

ROOT = Path(__file__).resolve().parent.parent
PROXY = ROOT / "adapters" / "anthropic_proxy.py"


class AgentError(RuntimeError):
    """kind: "timeout" | "output_cap" (a single response hit the output-token cap) | "unavailable" (not
    installed, not logged in, bad output) | "agent_error"."""

    def __init__(self, message: str, kind: str = "agent_error"):
        super().__init__(message)
        self.kind = kind


@dataclass(frozen=True)
class Request:
    prompt: str
    cwd: Path
    log: Path
    schema: dict | None = None
    access: str = "read"
    system: str = ""
    add_dirs: tuple[Path, ...] = ()
    resume: str | None = None
    web: bool = False
    thinking_budget: int = 0
    timeout_s: int = 3600
    pane: panes.Host | None = None  # the implementer may run interactively in a pane there (agentkit/panes.py)


@dataclass(frozen=True)
class Reply:
    session_id: str | None
    text: str
    structured: dict | None
    log: str
    usage: dict | None = field(default=None)


def child_env() -> dict:
    """AGENT_TO_AGENT: agent-to-agent traffic may be English (exempts japanese_gate).
    TRACEPARENT: a child CLI nests its OTel spans under the current task span."""
    env = {**os.environ, "AGENT_TO_AGENT": "1"}
    env.pop("TRACEPARENT", None)
    if tp := tracing.traceparent():
        env["TRACEPARENT"] = tp
    return env


def _exec(cmd: list[str], req: Request, env: dict, argv_prompt: list[str] | None = None) -> subprocess.CompletedProcess:
    """Runs cmd with the prompt on stdin, or cmd + argv_prompt; the log never shows a prompt in argv."""
    try:
        p = subprocess.run(cmd + (argv_prompt or []), cwd=req.cwd, capture_output=True, text=True,
                           input="" if argv_prompt else req.prompt, timeout=req.timeout_s, env=env)
    except subprocess.TimeoutExpired as e:
        raise AgentError(f"{cmd[0]} timed out after {req.timeout_s}s", "timeout") from e
    except FileNotFoundError as e:
        raise AgentError(f"{cmd[0]} is not installed", "unavailable") from e
    req.log.parent.mkdir(parents=True, exist_ok=True)
    req.log.write_text(f"$ {' '.join(cmd)}\n--- prompt\n{req.prompt}\n--- stdout\n{p.stdout}\n--- stderr\n{p.stderr}")
    return p


# ---------------------------------------------------------------- claude-code

# Explicit permissions for "edit", so a call never depends on a config dir's interactive defaultMode. The
# implementer works in an isolated worktree; these run the project's own build and test tooling, which is as
# powerful as `make verify` itself.
# --strict-mcp-config: pipeline calls use no MCP servers; loading the user's MCP tool definitions cost ~78k extra
# tokens per request (measured 2026-12-09: 86k -> 8k context, $0.35 -> $0.03 for a trivial reviewer call).
# --tools: only the tools the access level needs; the full tool set is ~12k tokens of prefill per request on a
# self-hosted server (measured 2026-12-09: 20k -> 8k context, ~13s -> ~5s for a trivial call).
EDIT_TOOLS = "Read,Edit,Write,Glob,Grep,Bash,Skill"
EDIT_ALLOWED = (
    "Read", "Edit", "Write", "Glob", "Grep",
    "Bash(make *)", "Bash(npm run *)", "Bash(npm test*)", "Bash(npx *)", "Bash(node *)",
    "Bash(python3 *)", "Bash(python *)", "Bash(pytest*)", "Bash(go test*)", "Bash(go build*)", "Bash(go vet*)",
    "Bash(cargo test*)", "Bash(cargo build*)", "Bash(cargo check*)",
    "Bash(ls*)", "Bash(cat *)", "Bash(head *)", "Bash(tail *)", "Bash(wc *)", "Bash(grep *)", "Bash(rg *)",
    "Bash(find *)", "Bash(git status*)", "Bash(git diff*)", "Bash(git log*)", "Bash(git show*)",
)
ACCESS_TOOLS = {"read": "Read,Grep,Glob", "probe": "Bash,Read,Grep,Glob"}

# Where a sandboxed command may still read under $HOME: language toolchains, never credentials or config.
TOOLCHAIN_READ = ("~/.local/bin", "~/.cache/uv", "~/.cargo", "~/.rustup", "~/go", "~/.nvm", "~/.npm", "~/.bun")
# Files the Read/Edit tools (which run outside the OS sandbox) must never open, even in an added directory.
SECRET_PATHS = ("~/.ssh/**", "~/.aws/**", "~/.gnupg/**", "~/.config/**", "~/.netrc", "~/.git-credentials", "**/.env",
                "**/.env.*", "**/*.env")


def sandbox_settings(req: Request) -> dict:
    """Claude Code settings that confine an agent that runs commands (the implementer; a reviewer that probes).

    Its commands run in an OS sandbox (bubblewrap): no network, writes only in the working directory and the
    added directories, no reads under $HOME except those and the toolchains. failIfUnavailable: no sandbox,
    no run (the default would run unconfined). The Read/Edit tools are outside the sandbox: they may read only
    the working directories (by default they read anywhere, checked 2026-12-10), with deny rules for credentials
    and config besides. Why: the implementer runs arbitrary commands (python3, make) chosen by a
    model that reads untrusted text (specs, code, issue content); one injected instruction could otherwise read
    keys and send them anywhere (2026-12-10 survey: Claude Code, Codex, Copilot all confine their agents)."""
    allow = [str(req.cwd), *map(str, req.add_dirs), *TOOLCHAIN_READ]
    return {
        "sandbox": {"enabled": True, "failIfUnavailable": True, "allowUnsandboxedCommands": False,
                    "network": {"allowedDomains": []},
                    "filesystem": {"denyRead": ["~/"], "allowRead": allow}},
        "permissions": {"blockReadsOutsideWorkingDirectories": True,
                        "deny": [f"{tool}({p})" for p in SECRET_PATHS for tool in ("Read", "Edit")]},
    }


def _port_open(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(1.0)
        return s.connect_ex(("127.0.0.1", port)) == 0


def ensure_proxy(model: Model) -> None:
    """Start the Anthropic adapter in front of the model's endpoint unless it is already listening."""
    if not model.proxy_port:
        raise AgentError(f"model {model.name} has an endpoint but no proxy_port", "unavailable")
    if _port_open(model.proxy_port):
        return
    log_dir = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "ageha"
    log_dir.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "AGEHA_PROXY_UPSTREAM": model.endpoint, "AGEHA_PROXY_PORT": str(model.proxy_port)}
    with open(log_dir / f"proxy-{model.name}.log", "a") as log:
        subprocess.Popen([sys.executable, "-I", str(PROXY)], env=env, stdout=log, stderr=log,
                         start_new_session=True)
    for _ in range(50):
        if _port_open(model.proxy_port):
            return
        time.sleep(0.1)
    raise AgentError(f"the adapter for {model.name} did not start; see {log_dir}", "unavailable")


def claude_code_env(model: Model, thinking_budget: int = 0, base: dict | None = None) -> dict:
    """Environment for Claude Code driving `model` (also used by bin/ageha-agent for interactive sessions)."""
    env = dict(base if base is not None else os.environ)
    if model.dedicated_config_dir():
        env["CLAUDE_CONFIG_DIR"] = str(model.dedicated_config_dir())
    if model.endpoint:
        ensure_proxy(model)
        env.pop("ANTHROPIC_API_KEY", None)
        env.update({"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{model.proxy_port}",
                    "ANTHROPIC_AUTH_TOKEN": "ageha-proxy", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                    "CLAUDE_CODE_ENABLE_CFC": "false", "DISABLE_AUTOUPDATER": "1"})
        if model.model_id:
            env["ANTHROPIC_MODEL"] = model.model_id
        if thinking_budget:
            env["ANTHROPIC_CUSTOM_HEADERS"] = f"x-ageha-thinking-budget: {thinking_budget}"
    return env


def _claude_code_args(model: Model, req: Request, permission_mode: str, extra_settings: dict | None = None) -> list[str]:
    """Flags shared by a headless call and an interactive session in a pane."""
    cmd = ["--strict-mcp-config"]
    if req.system:
        cmd += ["--append-system-prompt", req.system]
    if req.access == "edit":
        cmd += ["--tools", EDIT_TOOLS, "--permission-mode", permission_mode, "--allowedTools", ",".join(EDIT_ALLOWED)]
    else:
        tools = ACCESS_TOOLS[req.access] + (",WebSearch" if req.web else "")
        cmd += ["--tools", tools, "--allowedTools", tools]
    for d in req.add_dirs:
        cmd += ["--add-dir", str(d)]
    if req.access in ("edit", "probe"):
        cmd += ["--settings", json.dumps({**sandbox_settings(req), **(extra_settings or {})})]
    if model.model_id and not model.endpoint:
        cmd += ["--model", model.model_id]
    if req.resume:
        cmd += ["--resume", req.resume]
    return cmd


def claude_code(model: Model, req: Request) -> Reply:
    if req.access == "edit" and req.pane is not None:
        why = panes.unusable(model.config_dir(), req.cwd, req.prompt)
        if why is None:
            return claude_code_pane(model, req)
        print(f"[agent-task] the implementer runs headless: {why}", flush=True)
    cmd = [model.command(), "-p", "--output-format", "json"]
    if req.schema is not None:
        cmd += ["--json-schema", json.dumps(req.schema)]
    cmd += _claude_code_args(model, req, "acceptEdits")
    p = _exec(cmd, req, claude_code_env(model, req.thinking_budget, child_env()))
    lines = [line for line in p.stdout.strip().splitlines() if line.startswith("{")]
    if not lines:
        raise AgentError(f"{model.name} exited {p.returncode} without a JSON result; see {req.log}")
    try:
        d = json.loads(lines[-1])
    except json.JSONDecodeError as e:
        raise AgentError(f"{model.name} printed invalid JSON; see {req.log}") from e
    if d.get("is_error"):
        text = str(d.get("result"))
        kind = "output_cap" if "output token maximum" in text or "max_output_tokens" in text else "agent_error"
        raise AgentError(f"{model.name} reported an error: {text[:500]}; see {req.log}", kind)
    usage = {k: d.get(k) for k in ("usage", "total_cost_usd", "duration_ms", "duration_api_ms", "num_turns")}
    tracing.annotate(**tracing.usage_attrs(usage), **tracing.metadata(agent_session=d.get("session_id")))
    return Reply(d.get("session_id"), d.get("result") or "", d.get("structured_output"), str(req.log), usage)


def claude_code_pane(model: Model, req: Request) -> Reply:
    """The implementer as an interactive session in a pane (agentkit/panes.py): same tools, permissions and
    sandbox as headless, but anything outside the allow list is refused without asking (dontAsk)."""
    assert req.pane is not None
    done = req.log.with_suffix(".stop.json")
    req.log.parent.mkdir(parents=True, exist_ok=True)
    cmd = [model.command(), *_claude_code_args(model, req, "dontAsk", panes.stop_hook(done)), "--", req.prompt]
    req.log.write_text(f"$ {' '.join(cmd[:-1])} PROMPT\n--- prompt\n{req.prompt}\n--- interactive, in a Rex pane\n")
    started = time.time()
    try:
        record = panes.run(cmd, claude_code_env(model, req.thinking_budget, child_env()), req.cwd, done, req.pane,
                           req.timeout_s, panes.session_started(model.config_dir(), req.cwd, started))
    except TimeoutError as e:
        raise AgentError(f"{model.name}: {e}", "timeout") from e
    except RuntimeError as e:
        raise AgentError(f"{model.name}: {e}") from e
    with req.log.open("a") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    usage = panes.usage(Path(record.get("transcript_path") or "/nonexistent"), since=started)
    tracing.annotate(**tracing.usage_attrs(usage), **tracing.metadata(agent_session=record.get("session_id")))
    return Reply(record.get("session_id"), record.get("last_assistant_message") or "", None, str(req.log), usage)


# ---------------------------------------------------------------- codex-cli

def _strict(schema):
    """Its structured outputs want a type on every node; add "string" to bare enums."""
    if isinstance(schema, dict):
        out = {k: _strict(v) for k, v in schema.items()}
        if "enum" in out and "type" not in out:
            out["type"] = "string"
        return out
    if isinstance(schema, list):
        return [_strict(v) for v in schema]
    return schema


def codex_cli(model: Model, req: Request) -> Reply:
    with tempfile.TemporaryDirectory() as tmp:
        last = Path(tmp) / ("last.json" if req.schema is not None else "last.txt")
        sandbox = "read-only" if req.access == "read" else "workspace-write"
        cmd = [model.command(), "exec", "--ephemeral", "-s", sandbox, "-C", str(req.cwd)]
        for d in req.add_dirs:
            cmd += ["--add-dir", str(d)]
        if model.model_id:
            cmd += ["-m", model.model_id]
        if req.schema is not None:
            schema_file = Path(tmp) / "schema.json"
            schema_file.write_text(json.dumps(_strict(req.schema)))
            cmd += ["--output-schema", str(schema_file)]
        cmd += ["-o", str(last), "-"]
        p = _exec(cmd, _with_system(req), child_env())
        if p.returncode != 0 or not last.is_file():
            raise AgentError(f"{model.name} exited {p.returncode}: {(p.stderr or p.stdout).strip()[-300:]}", "unavailable")
        text = last.read_text()
    if req.schema is None:
        return Reply(None, text, None, str(req.log))
    try:
        return Reply(None, text, json.loads(text), str(req.log))
    except json.JSONDecodeError as e:
        raise AgentError(f"{model.name} returned non-JSON output; see {req.log}", "unavailable") from e


# ---------------------------------------------------------------- agy-cli

def agy_cli(model: Model, req: Request) -> Reply:
    if model.model_id:
        raise AgentError("the agy-cli runtime cannot select a model_id", "unavailable")
    req = _with_system(req)
    cmd = [model.command(), "--output-format", "json", "--sandbox", "--dangerously-skip-permissions",
           "--disable-slash-commands"]
    if req.schema is not None:
        cmd += ["--json-schema", json.dumps(req.schema)]
    for d in req.add_dirs:
        cmd += ["--add-dir", str(d)]
    # -p takes the prompt as its value and stdin is not read (verified 2026-12-09); the attached form keeps a
    # prompt that starts with '---' from being parsed as an option.
    p = _exec(cmd, req, child_env(), argv_prompt=[f"-p={req.prompt}"])
    lines = [ln for ln in p.stdout.strip().splitlines() if ln.startswith("{")]
    if p.returncode != 0 or not lines:
        raise AgentError(f"{model.name} exited {p.returncode}: {(p.stderr or p.stdout).strip()[-300:]}", "unavailable")
    try:
        d = json.loads(lines[-1])
    except json.JSONDecodeError as e:
        raise AgentError(f"{model.name} printed invalid JSON; see {req.log}", "unavailable") from e
    if d.get("status") != "SUCCESS":  # {conversation_id, status, response, structured_output, ...}
        raise AgentError(f"{model.name} status {d.get('status')}: {str(d.get('error') or d.get('response'))[:300]}",
                         "unavailable")
    structured = d.get("structured_output")
    if req.schema is not None and not isinstance(structured, dict):
        raise AgentError(f"{model.name} returned no structured output; see {req.log}", "unavailable")
    return Reply(d.get("conversation_id"), str(d.get("response") or ""), structured, str(req.log))


def _with_system(req: Request) -> Request:
    """Runtimes without a system-prompt flag get the role text in front of the prompt."""
    if not req.system:
        return req
    return Request(**{**req.__dict__, "prompt": f"{req.system}\n\n{req.prompt}", "system": ""})


RUNTIMES = {"claude-code": claude_code, "codex-cli": codex_cli, "agy-cli": agy_cli}
# Runtimes whose adapter honors Request.resume (continuing an earlier session in place).
RESUMES = frozenset({"claude-code"})


def call(model: Model, req: Request) -> Reply:
    if model.runtime not in RUNTIMES:
        raise AgentError(f"model {model.name} has unknown runtime {model.runtime!r}", "unavailable")
    return RUNTIMES[model.runtime](model, req)
