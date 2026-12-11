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

import contextlib
import dataclasses
import itertools
import json
import re
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from . import modelfacts, panes, tracing
from .registry import Model

ROOT = Path(__file__).resolve().parent.parent
PROXY = ROOT / "adapters" / "anthropic_proxy.py"


def _agent_timeout_s() -> int:
    from .fit import agent_timeout_s  # fit reads the tunable (and its environment override)
    return agent_timeout_s()


class AgentError(RuntimeError):
    """kind: "timeout" | "output_cap" (a single response hit the output-token cap) | "unavailable" (not
    installed, not logged in, bad output) | "rate_limited" (a usage, rate or quota limit: the model is out of
    service for a while) | "agent_error"."""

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
    timeout_s: int = field(default_factory=lambda: _agent_timeout_s())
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


_STREAM_SEQ_LOCK = threading.Lock()
_STREAM_SEQ = itertools.count(1)
_SECRET_NAME_PARTS = ("TOKEN", "KEY", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL", "AUTH")
_TOP_KEYS = ("type", "subtype", "is_error", "event")
_CLAUDE_INPUT_KEYS = ("file_path", "command", "pattern", "description")
_CODEX_ITEM_KEYS = ("type", "command", "exit_code", "text")
_AGY_STEP_KEYS = ("step_index", "state", "step_type", "tool_name")
_AGY_PARAM_KEYS = ("Path", "CommandLine", "Command", "Query", "Pattern")


def _stream_stamp() -> tuple[float, int]:
    with _STREAM_SEQ_LOCK:
        return time.time(), next(_STREAM_SEQ)


def _stream_write(f, data: bytes) -> None:
    """Write one complete stream line; a short write is treated as an OSError."""
    n = f.write(data)
    if n is None or n < len(data):
        raise OSError(f"short stream write: {n} of {len(data)} bytes")


def _close_quietly(f) -> None:
    if f is not None:
        try:
            f.close()
        except OSError:
            pass


def _env_secrets(env: dict) -> tuple[str, ...]:
    """Secret values (>= 8 chars) from env vars whose name indicates a credential."""
    return tuple(dict.fromkeys(
        v for k, v in env.items()
        if isinstance(k, str) and isinstance(v, str) and len(v) >= 8
        and any(part in k.upper() for part in _SECRET_NAME_PARTS)
    ))


def mask(s: str, secrets: Sequence[str]) -> str:
    """Mask every secret in `s` (overlapping occurrences and secrets formed by `***` included)."""
    active = tuple(sec for sec in secrets if isinstance(sec, str) and len(sec) >= 8)
    if not s or not active:
        return s
    while True:
        marked = bytearray(len(s))
        found = False
        for sec in active:
            slen, start = len(sec), 0
            while (idx := s.find(sec, start)) != -1:
                found = True
                marked[idx:idx + slen] = b"\x01" * slen
                start = idx + 1
        if not found:
            return s
        out, i, n = [], 0, len(s)
        while i < n:
            j, flag = i, marked[i]
            while j < n and marked[j] == flag:
                j += 1
            out.append("***" if flag else s[i:j])
            i = j
        s = "".join(out)


def _safe_prefix_len(masked: str, secrets: tuple[str, ...]) -> int:
    """Largest k (0 <= k <= len(masked)) where no non-empty suffix of masked[:k] is a proper prefix of a secret."""
    if not masked or not secrets:
        return len(masked)
    for k in range(len(masked), 0, -1):
        last = masked[k - 1]
        if not any(sec[n - 1] == last and masked[k - n:k] == sec[:n]
                   for sec in secrets for n in range(1, min(k, len(sec) - 1) + 1)):
            return k
    return 0


class _StreamReducer:
    """Per-call reducer: allowlists event fields, masks secrets, and buffers split agy text_delta prefixes."""

    def __init__(self, secrets: Sequence[str] = ()):
        self._secrets = tuple(sec for sec in secrets if isinstance(sec, str) and len(sec) >= 8)
        self._pending: dict[int | str | None, str] = {}

    def mask(self, s: str) -> str:
        return mask(s, self._secrets)

    def _copy(self, src: dict, keys: tuple[str, ...]) -> dict:
        out: dict = {}
        for k in keys:
            if k not in src:
                continue
            v = src[k]
            if isinstance(v, str):
                out[k] = self.mask(v)
            elif v is None or isinstance(v, (bool, int, float)):
                out[k] = v
        return out

    def line(self, raw: str) -> str:
        try:
            d = json.loads(raw)
        except (ValueError, RecursionError):
            return "{}"
        if not isinstance(d, dict):
            return "{}"
        out = self._copy(d, _TOP_KEYS)
        if d.get("type") == "assistant" and isinstance(msg := d.get("message"), dict) and isinstance(msg.get("content"), list):
            content = []
            for c in msg["content"]:
                if not isinstance(c, dict):
                    continue
                rc, ctype = self._copy(c, ("type",)), c.get("type")
                if ctype == "tool_use":
                    rc.update(self._copy(c, ("name",)))
                    if isinstance(c.get("input"), dict):
                        rc["input"] = self._copy(c["input"], _CLAUDE_INPUT_KEYS)
                elif ctype in ("thinking", "text"):
                    rc.update(self._copy(c, (ctype,)))
                content.append(rc)
            out["message"] = {"content": content}
        if isinstance(item := d.get("item"), dict):
            ritem = self._copy(item, _CODEX_ITEM_KEYS)
            if isinstance(item.get("changes"), list):
                ritem["changes"] = [p for ch in item["changes"] if isinstance(ch, dict) and (p := self._copy(ch, ("path",)))]
            out["item"] = ritem
        if isinstance(su := d.get("step_update"), dict):
            rsu = self._copy(su, _AGY_STEP_KEYS)
            if isinstance(delta := su.get("text_delta"), str):
                si = su.get("step_index")
                key = si if (type(si) is int or isinstance(si, str)) else None
                masked = self.mask(self._pending.get(key, "") + delta)
                k = _safe_prefix_len(masked, self._secrets)
                rsu["text_delta"], self._pending[key] = masked[:k], masked[k:]
            if isinstance(ti := su.get("tool_info"), dict) and isinstance(ti.get("parameters"), dict):
                rsu["tool_info"] = {"parameters": self._copy(ti["parameters"], _AGY_PARAM_KEYS)}
            out["step_update"] = rsu
        return json.dumps(out, ensure_ascii=False)


def _text(raw: bytes) -> str:
    """Child output as text with universal newlines ("\\r\\n" and a lone "\\r" become "\\n"), as text=True gave.
    Undecodable bytes are replaced: the output of a started call is always returned."""
    return raw.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")


def _exec(cmd: list[str], req: Request, env: dict, argv_prompt: list[str] | None = None,
          who: str = "") -> subprocess.CompletedProcess:
    """Runs cmd with the prompt on stdin (or cmd + argv_prompt) and streams reduced events."""
    full_cmd = cmd + (argv_prompt or [])
    stdin_bytes = ("" if argv_prompt else req.prompt).encode("utf-8")
    reducer = _StreamReducer(_env_secrets(env))
    stream_lock, io_lock = threading.Lock(), threading.Lock()
    sf = None
    if who:
        stream_path = req.log.with_suffix(".stream")
        try:
            stream_path.parent.mkdir(parents=True, exist_ok=True)
            sf = open(stream_path, "ab", buffering=0)
            _stream_write(sf, f"#who\t{who}\n".encode("utf-8"))
        except OSError:
            _close_quietly(sf)
            sf = None
    try:
        try:
            proc = subprocess.Popen(full_cmd, cwd=req.cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, env=env)
        except FileNotFoundError as e:
            raise AgentError(f"{cmd[0]} is not installed", "unavailable") from e

        stdout_parts: list[str] = []
        stderr_chunks: list[bytes] = []

        def _write_stdin() -> None:
            try:
                if stdin_bytes and proc.stdin is not None:
                    proc.stdin.write(stdin_bytes)
            except OSError:
                pass
            finally:
                _close_quietly(proc.stdin)

        def _read_stderr() -> None:
            try:
                assert proc.stderr is not None
                while chunk := proc.stderr.read1(4096):
                    with io_lock:
                        stderr_chunks.append(chunk)
            except OSError:
                pass
            finally:
                _close_quietly(proc.stderr)

        def _read_stdout() -> None:
            nonlocal sf
            try:
                assert proc.stdout is not None
                while raw_bytes := proc.stdout.readline():
                    line = raw_bytes.decode("utf-8", "replace").removesuffix("\n").removesuffix("\r")
                    with io_lock:
                        stdout_parts.append(_text(raw_bytes))
                    with stream_lock:
                        active = sf is not None
                    if active:
                        ts, seq = _stream_stamp()
                        payload = f"{ts:.3f}\t{seq}\t{reducer.line(line)}\n".encode("utf-8")
                        with stream_lock:
                            if sf is not None:
                                try:
                                    _stream_write(sf, payload)
                                except OSError:
                                    _close_quietly(sf)
                                    sf = None
            except OSError:
                pass
            finally:
                _close_quietly(proc.stdout)

        threads = [threading.Thread(target=fn, daemon=True) for fn in (_write_stdin, _read_stderr, _read_stdout)]
        deadline = time.monotonic() + req.timeout_s
        for th in threads:
            th.start()
        try:
            proc.wait(timeout=req.timeout_s)
            # timeout_s bounds the whole read, as communicate(timeout) did: a process the CLI left behind may
            # keep its stdout or stderr open after the CLI itself exited.
            for th in threads[2], threads[1]:
                th.join(timeout=max(0.0, deadline - time.monotonic()))
                if th.is_alive():
                    raise subprocess.TimeoutExpired(full_cmd, req.timeout_s)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            for th in threads:
                th.join(timeout=2.0)
            with io_lock:
                out_so_far = "".join(stdout_parts)
                err_so_far = _text(b"".join(stderr_chunks))
            te = subprocess.TimeoutExpired(full_cmd, req.timeout_s, output=out_so_far, stderr=err_so_far)
            raise AgentError(f"{cmd[0]} timed out after {req.timeout_s}s", "timeout") from te
        threads[0].join(timeout=1.0)
        with io_lock:
            out_text = "".join(stdout_parts)
            err_text = _text(b"".join(stderr_chunks))
        return subprocess.CompletedProcess(full_cmd, proc.returncode, out_text, err_text)
    finally:
        with stream_lock:
            _close_quietly(sf)
            sf = None


_IN_FLIGHT_LOCK = threading.Lock()
_IN_FLIGHT: dict[str, int] = {}
_RECORD_WARNED = False


@contextlib.contextmanager
def _track_in_flight(scope: str):
    """Count other in-flight calls to `scope` in this process when a call starts."""
    with _IN_FLIGHT_LOCK:
        concurrent = _IN_FLIGHT.get(scope, 0)
        _IN_FLIGHT[scope] = concurrent + 1
    try:
        yield concurrent
    finally:
        with _IN_FLIGHT_LOCK:
            left = _IN_FLIGHT.get(scope, 1) - 1
            if left <= 0:
                _IN_FLIGHT.pop(scope, None)
            else:
                _IN_FLIGHT[scope] = left


def _warn_record_error(err: Exception) -> None:
    global _RECORD_WARNED
    warn = False
    with _IN_FLIGHT_LOCK:
        if not _RECORD_WARNED:
            _RECORD_WARNED = True
            warn = True
    if warn:
        try:
            print(f"[ageha] could not record model facts: {err}", file=sys.stderr)
        except Exception:
            pass


def _record_fact(obs: modelfacts.Observation) -> None:
    try:
        modelfacts.record(obs)
    except Exception as e:
        _warn_record_error(e)


def _parse_and_record(parser_name: str, scope: str, model_id: str, outcome: modelfacts.Outcome,
                      stdout: str, concurrent: int, *, ok: bool) -> None:
    try:
        parser = getattr(modelfacts, parser_name)
        obs = parser(scope, model_id, outcome, stdout, at=time.time(), concurrent=concurrent)
        obs = dataclasses.replace(obs, ok=ok)
    except Exception as e:
        _warn_record_error(e)
        return
    _record_fact(obs)


def _as_text(v: str | bytes | None) -> str:
    if isinstance(v, bytes):
        return v.decode("utf-8", "replace")
    return v if isinstance(v, str) else ""


def _last_claude_result(stdout: str) -> tuple[str, dict] | None:
    """The last stdout line whose JSON object has type == 'result', as (line, parsed)."""
    found: tuple[str, dict] | None = None
    for line in stdout.split("\n"):
        try:
            d = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(d, dict) and d.get("type") == "result":
            found = (line, d)
    return found


def _last_agy_result(stdout: str) -> dict | None:
    """The inner 'result' dict of the last stdout line whose JSON object has event == 'result'."""
    found: dict | None = None
    for line in stdout.split("\n"):
        try:
            d = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(d, dict) and d.get("event") == "result" and isinstance(d.get("result"), dict):
            found = d["result"]
    return found


def _facts_stdout(parser_name: str, stdout: str) -> str:
    """Adapt multi-line stream-json stdout to the single-object input modelfacts parsers expect."""
    if parser_name == "from_claude":
        found = _last_claude_result(stdout)
        return found[0] if found is not None else ""
    if parser_name == "from_agy":
        res = _last_agy_result(stdout)
        return json.dumps(res, ensure_ascii=False) if res is not None else ""
    return stdout


def _run_cli(model: Model, cmd: list[str], req: Request, env: dict, parser_name: str,
             parse_reply: Callable[[subprocess.CompletedProcess], Reply],
             argv_prompt: list[str] | None = None) -> Reply:
    """Run a headless CLI adapter and record one observation if the process started."""
    sc = modelfacts.scope(model)
    model_id = model.model_id or ""
    timed_out_err: AgentError | None = None
    with _track_in_flight(sc) as concurrent:
        t0 = time.monotonic()
        try:
            p = _exec(cmd, req, env, argv_prompt=argv_prompt, who=model.name)
        except AgentError as err:
            if err.kind != "timeout":
                raise
            elapsed = time.monotonic() - t0
            timed_out_err = err
        else:
            elapsed = time.monotonic() - t0
    if timed_out_err is not None:
        cause = timed_out_err.__cause__
        stdout = _as_text(cause.stdout) if isinstance(cause, subprocess.TimeoutExpired) else ""
        stderr = _as_text(cause.stderr) if isinstance(cause, subprocess.TimeoutExpired) else ""
        outcome = modelfacts.Outcome(exit_code=None, timed_out=True, elapsed_s=elapsed, stderr=stderr)
        _parse_and_record(parser_name, sc, model_id, outcome, _facts_stdout(parser_name, stdout), concurrent, ok=False)
        raise timed_out_err
    outcome = modelfacts.Outcome(exit_code=p.returncode, timed_out=False, elapsed_s=elapsed, stderr=p.stderr)
    ok = False
    try:
        # Written here (not in _exec) so a log-write error still records the started CLI call; cmd omits argv_prompt.
        req.log.parent.mkdir(parents=True, exist_ok=True)
        req.log.write_text(f"$ {' '.join(cmd)}\n--- prompt\n{req.prompt}\n--- stdout\n{p.stdout}\n--- stderr\n{p.stderr}")
        reply = parse_reply(p)
        ok = True
        return reply
    finally:
        _parse_and_record(parser_name, sc, model_id, outcome, _facts_stdout(parser_name, p.stdout), concurrent, ok=ok)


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
    cmd = [model.command(), "-p", "--output-format", "stream-json", "--verbose"]
    if req.schema is not None:
        cmd += ["--json-schema", json.dumps(req.schema)]
    cmd += _claude_code_args(model, req, "acceptEdits")
    env = claude_code_env(model, req.thinking_budget, child_env())

    def _parse(p: subprocess.CompletedProcess) -> Reply:
        found = _last_claude_result(p.stdout)
        if found is None:
            out = (p.stderr + p.stdout).strip()
            raise AgentError(f"{model.name} exited {p.returncode} without a JSON result; see {req.log}"
                             + (f": {out[-300:]}" if limited(out) else ""),  # the limit's own words say when it is back
                             "rate_limited" if limited(out) else "agent_error")
        _, d = found
        if d.get("is_error"):
            text = str(d.get("result"))
            kind = ("output_cap" if "output token maximum" in text or "max_output_tokens" in text
                    else "rate_limited" if limited(text) else "agent_error")
            raise AgentError(f"{model.name} reported an error: {text[:500]}; see {req.log}", kind)
        usage = {k: d.get(k) for k in ("usage", "total_cost_usd", "duration_ms", "duration_api_ms", "num_turns")}
        tracing.annotate(**tracing.usage_attrs(usage), **tracing.metadata(agent_session=d.get("session_id")))
        return Reply(d.get("session_id"), d.get("result") or "", d.get("structured_output"), str(req.log), usage)

    return _run_cli(model, cmd, req, env, "from_claude", _parse)


def claude_code_pane(model: Model, req: Request) -> Reply:
    """The implementer as an interactive session in a pane (agentkit/panes.py): same tools, permissions and
    sandbox as headless, but anything outside the allow list is refused without asking (dontAsk)."""
    assert req.pane is not None
    done = req.log.with_suffix(".stop.json")
    req.log.parent.mkdir(parents=True, exist_ok=True)
    cmd = [model.command(), *_claude_code_args(model, req, "dontAsk", panes.stop_hook(done)), "--", req.prompt]
    req.log.write_text(f"$ {' '.join(cmd[:-1])} PROMPT\n--- prompt\n{req.prompt}\n--- interactive, in a Rex pane\n")
    env = claude_code_env(model, req.thinking_budget, child_env())
    sc = modelfacts.scope(model)
    orig_pane = req.pane
    open_called = False
    opened = False

    def _open(argv: list[str], cwd: Path) -> str | None:
        nonlocal open_called, opened
        open_called = True
        block = orig_pane.open(argv, cwd)
        if block:
            opened = True
        return block

    host = panes.Host(open=_open, alive=orig_pane.alive)
    started = time.time()
    handed = False
    ok = False
    in_tok: int | None = None
    out_tok: int | None = None
    elapsed = 0.0
    concurrent = 0
    try:
        with _track_in_flight(sc) as concurrent:
            t0 = time.monotonic()
            try:
                record = panes.run(cmd, env, req.cwd, done, host, req.timeout_s,
                                   panes.session_started(model.config_dir(), req.cwd, started))
            except TimeoutError as e:
                handed = opened or not open_called
                raise AgentError(f"{model.name}: {e}", "timeout") from e
            except RuntimeError as e:
                handed = opened
                raise AgentError(f"{model.name}: {e}") from e
            except BaseException:
                handed = opened
                raise
            finally:
                elapsed = time.monotonic() - t0
        handed = True
        with req.log.open("a") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
        usage = panes.usage(Path(record.get("transcript_path") or "/nonexistent"), since=started)
        toks = usage.get("usage") if isinstance(usage, dict) else None
        if isinstance(toks, dict):
            if type(toks.get("input_tokens")) is int:
                in_tok = toks["input_tokens"]
            if type(toks.get("output_tokens")) is int:
                out_tok = toks["output_tokens"]
        tracing.annotate(**tracing.usage_attrs(usage), **tracing.metadata(agent_session=record.get("session_id")))
        reply = Reply(record.get("session_id"), record.get("last_assistant_message") or "", None, str(req.log), usage)
        ok = True
        return reply
    finally:
        if handed:
            _record_fact(modelfacts.Observation(
                scope=sc, at=time.time(), ok=ok, input_tokens=in_tok, output_tokens=out_tok,
                elapsed_s=elapsed, stated_context_window=None, stated_max_output_tokens=None,
                overflow=False, error_n_ctx=None, error_prompt_tokens=None, rate_limited=False,
                concurrent=concurrent))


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


LIMIT_WORDS = re.compile(r"usage limit|rate.?limit|quota|too many requests|(?:HTTP|status|error|code)\W{0,3}429\b|overloaded|try again at",
                         re.IGNORECASE)


def limited(text: str) -> bool:
    """A CLI's words for a usage, rate or quota limit."""
    return bool(LIMIT_WORDS.search(text or ""))


def _codex_error_detail(stdout: str, stderr: str) -> str:
    """Failed codex detail: the last error message in JSONL events (it names the cause; stderr may hold only
    warnings), else stderr, else the end of stdout."""
    last_err = ""
    for line in stdout.split("\n"):
        try:
            d = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(d, dict):
            continue
        t = d.get("type")
        if t == "turn.failed":
            err = d.get("error")
            if isinstance(err, dict) and isinstance(err.get("message"), str) and err["message"].strip():
                last_err = err["message"]
        elif t == "error":
            if isinstance(d.get("message"), str) and d["message"].strip():
                last_err = d["message"]
    if last_err:
        return last_err.strip()[-300:]
    if stderr.strip():
        return stderr.strip()[-300:]
    return stdout.strip()[-300:]


def codex_cli(model: Model, req: Request) -> Reply:
    with tempfile.TemporaryDirectory() as tmp:
        last = Path(tmp) / ("last.json" if req.schema is not None else "last.txt")
        sandbox = "read-only" if req.access == "read" else "workspace-write"
        cmd = [model.command(), "exec", "--ephemeral", "--json", "-s", sandbox, "-C", str(req.cwd)]
        for d in req.add_dirs:
            cmd += ["--add-dir", str(d)]
        if model.model_id:
            cmd += ["-m", model.model_id]
        if req.schema is not None:
            schema_file = Path(tmp) / "schema.json"
            schema_file.write_text(json.dumps(_strict(req.schema)))
            cmd += ["--output-schema", str(schema_file)]
        cmd += ["-o", str(last), "-"]

        def _parse(p: subprocess.CompletedProcess) -> Reply:
            if p.returncode != 0 or not last.is_file():
                detail = _codex_error_detail(p.stdout, p.stderr)
                raise AgentError(f"{model.name} exited {p.returncode}: {detail}",
                                 "rate_limited" if limited(detail) else "unavailable")
            text = last.read_text()
            if req.schema is None:
                return Reply(None, text, None, str(req.log))
            try:
                return Reply(None, text, json.loads(text), str(req.log))
            except json.JSONDecodeError as e:
                raise AgentError(f"{model.name} returned non-JSON output; see {req.log}", "unavailable") from e

        return _run_cli(model, cmd, _with_system(req), child_env(), "from_codex", _parse)


# ---------------------------------------------------------------- agy-cli

def agy_cli(model: Model, req: Request) -> Reply:
    if model.model_id:
        raise AgentError("the agy-cli runtime cannot select a model_id", "unavailable")
    req = _with_system(req)
    cmd = [model.command(), "--output-format", "stream-json", "--sandbox", "--dangerously-skip-permissions",
           "--disable-slash-commands"]
    if req.schema is not None:
        cmd += ["--json-schema", json.dumps(req.schema)]
    for d in req.add_dirs:
        cmd += ["--add-dir", str(d)]

    def _parse(p: subprocess.CompletedProcess) -> Reply:
        d = _last_agy_result(p.stdout)
        if p.returncode != 0 or d is None:
            detail = (p.stderr or p.stdout).strip()[-300:]
            raise AgentError(f"{model.name} exited {p.returncode}: {detail}",
                             "rate_limited" if limited(p.stderr) else "unavailable")
        if d.get("status") != "SUCCESS":  # {conversation_id, status, response, structured_output, ...}
            detail = str(d.get('error') or d.get('response'))[:300]
            raise AgentError(f"{model.name} status {d.get('status')}: {detail}",
                             "rate_limited" if limited(detail) else "unavailable")
        structured = d.get("structured_output")
        if req.schema is not None and not isinstance(structured, dict):
            raise AgentError(f"{model.name} returned no structured output; see {req.log}", "unavailable")
        return Reply(d.get("conversation_id"), str(d.get("response") or ""), structured, str(req.log))

    # -p takes the prompt as its value and stdin is not read (verified 2026-12-09); the attached form keeps a
    # prompt that starts with '---' from being parsed as an option.
    return _run_cli(model, cmd, req, child_env(), "from_agy", _parse, argv_prompt=[f"-p={req.prompt}"])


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
