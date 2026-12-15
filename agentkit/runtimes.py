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
import contextvars
import dataclasses
import errno
import fnmatch
import itertools
import json
import re
import os
import queue
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from . import admission, langgraph_env, modelfacts, panes, toolchain, tracing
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
    browser: str = ""  # "operate" or "look": the confined browser as an MCP server when available (agentkit/browser.py)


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


# ---------------------------------------------------------------- live stream of a headless call
#
# While a headless CLI runs, each stdout line is reduced to an allowlist of fields, masked, and appended to
# req.log.with_suffix(".stream") as "ts\tseq\tjson\n" after a first line "#who\t<model>\n". The stream is best
# effort: a failed open or write stops it for that call and never changes the call's outcome. A reader
# attributes a stream file to a model only when it starts with a complete "#who\t<name>\n" line, and counts
# only lines that end with "\n".

_SEQ = itertools.count(1)
_SEQ_LOCK = threading.Lock()
_SECRET_NAME = re.compile(r"TOKEN|KEY|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH", re.IGNORECASE)
_CREATE = os.O_WRONLY | os.O_CREAT | os.O_EXCL
_DRAIN_S = 1.0  # how long a call waits, once its child is done, for its pipes (a grandchild may hold them) or its stream writer


def _secrets(env: dict) -> tuple[str, ...]:
    return tuple(sorted({v for k, v in env.items() if _SECRET_NAME.search(k) and isinstance(v, str) and len(v) >= 8}))


def mask(s: str, secrets: tuple[str, ...]) -> str:
    """Replace every maximal run of characters covered by an occurrence of a secret with "***", until none is left
    (a "***" written next to other text may itself form a secret)."""
    while True:
        spans = []
        for sec in secrets:
            i = s.find(sec)
            while i != -1:
                spans.append((i, i + len(sec)))
                i = s.find(sec, i + 1)
        if not spans:
            return s
        merged: list[list[int]] = []
        for a, b in sorted(spans):
            if merged and a <= merged[-1][1]:  # overlapping or adjacent: one run of marked characters
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        out, pos = [], 0
        for a, b in merged:
            out += [s[pos:a], "***"]
            pos = b
        out.append(s[pos:])
        s = "".join(out)


def _ends_with_secret_start(s: str, k: int, secrets: tuple[str, ...]) -> bool:
    """Whether some non-empty suffix of s[:k] is a proper prefix of a secret."""
    return any(s.endswith(sec[:n], 0, k) for sec in secrets for n in range(1, min(k, len(sec) - 1) + 1))


_DROP = object()


class _StreamReducer:
    """One call's reduction of stdout lines to the allowlisted fields, masked. Holds per-step agy text."""

    def __init__(self, secrets: tuple[str, ...]):
        self.secrets = secrets
        self.pending: dict[str, str] = {}

    def _v(self, v):
        if isinstance(v, str):
            return mask(v, self.secrets)
        if v is None or isinstance(v, (bool, int, float)):
            return v
        return _DROP

    def _pick(self, src: dict, keys: tuple[str, ...]) -> dict:
        out = {}
        for k in keys:
            if k in src and (v := self._v(src[k])) is not _DROP:
                out[k] = v
        return out

    def _content_item(self, it) -> dict:
        if not isinstance(it, dict):
            return {}
        out = self._pick(it, ("type",))
        t = it.get("type")
        if t == "tool_use":
            out.update(self._pick(it, ("name",)))
            if isinstance(it.get("input"), dict):
                out["input"] = self._pick(it["input"], ("file_path", "command", "pattern", "description"))
        elif t == "thinking":
            out.update(self._pick(it, ("thinking",)))
        elif t == "text":
            out.update(self._pick(it, ("text",)))
        return out

    def _text_delta(self, step, delta: str) -> str:
        key = json.dumps(step) if self._v(step) is not _DROP else "null"
        masked = mask(self.pending.get(key, "") + delta, self.secrets)
        k = len(masked)
        while k > 0 and _ends_with_secret_start(masked, k, self.secrets):
            k -= 1
        self.pending[key] = masked[k:]
        return masked[:k]

    def _step(self, su: dict) -> dict:
        out = self._pick(su, ("step_index", "state", "step_type", "tool_name"))
        if isinstance(su.get("text_delta"), str):
            out["text_delta"] = self._text_delta(su.get("step_index"), su["text_delta"])
        info = su.get("tool_info")
        if isinstance(info, dict) and isinstance(info.get("parameters"), dict):
            out["tool_info"] = {"parameters": self._pick(info["parameters"],
                                                         ("Path", "CommandLine", "Command", "Query", "Pattern"))}
        return out

    def reduce(self, raw: str) -> dict:
        try:
            d = json.loads(raw)
        except (ValueError, RecursionError):
            return {}
        if not isinstance(d, dict):
            return {}
        out = self._pick(d, ("type", "subtype", "is_error", "event"))
        msg = d.get("message")
        if d.get("type") == "assistant" and isinstance(msg, dict) and isinstance(msg.get("content"), list):
            out["message"] = {"content": [self._content_item(it) for it in msg["content"]]}
        item = d.get("item")
        if isinstance(item, dict):
            r = self._pick(item, ("type", "command", "exit_code", "text"))
            if isinstance(item.get("changes"), list):
                r["changes"] = [self._pick(c, ("path",)) if isinstance(c, dict) else {} for c in item["changes"]]
            out["item"] = r
        if isinstance(d.get("step_update"), dict):
            out["step_update"] = self._step(d["step_update"])
        return out

    def line(self, raw: str) -> str:
        return json.dumps(self.reduce(raw), ensure_ascii=False)


def _stream_write(f, data: bytes) -> None:
    """One write of one stream line; a short write is a failure."""
    n = f.write(data)
    if n is None or n < len(data):
        raise OSError(f"short write to the stream file ({n} of {len(data)} bytes)")


def _create_private(path: Path) -> int:
    """A new file at path, mode 0600 from the moment it exists; an existing file there is removed, never reused."""
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
    fd = os.open(path, _CREATE, 0o600)
    try:
        os.fchmod(fd, 0o600)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _open_stream(path: Path):
    """The stream file, created anew (as _create_private), or None when it cannot be."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)
    except OSError:
        return None
    fd = None
    try:
        fd = os.open(path, _CREATE, 0o600)
        os.fchmod(fd, 0o600)
        return os.fdopen(fd, "wb", buffering=0)
    except OSError:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(path)
        return None


_END = object()


class _Stream:
    """The live stream of one call (see above). The stdout reader only stamps and enqueues each line (event); one
    writer thread per call reduces, masks and writes them, so a slow or failing write never holds up the reading."""

    def __init__(self, path: Path, who: str, env: dict):
        self.secrets = _secrets(env)
        self.reducer = _StreamReducer(self.secrets)
        self.q: queue.SimpleQueue = queue.SimpleQueue()
        self.f = _open_stream(path)  # only the writer touches it after this
        self.writer: threading.Thread | None = None
        if self.f is None:
            return
        self.q.put(f"#who\t{mask(who, self.secrets)}\n")  # checked by the writer like every line (_line)
        self.writer = threading.Thread(target=self._write_all, daemon=True)
        self.writer.start()

    def _leaks(self, line: str) -> bool:
        return any(s in line for s in self.secrets)

    def event(self, raw: str) -> None:
        """Called by the stdout reader for each line, as it is read: stamp it and hand it to the writer."""
        if self.writer is None:
            return
        with _SEQ_LOCK:
            ts, seq = time.time(), next(_SEQ)
        self.q.put((ts, seq, raw))

    def _line(self, item) -> bytes | None:
        """The stream line of a queued item, checked last as a whole: a line holding a secret falls back to its
        empty form, and one that still holds a secret (through its ts or seq, e.g. a clock frozen at a secret's
        digits) is withheld (None)."""
        if isinstance(item, str):
            line, fallback = item, "#who\t***\n"
        else:
            ts, seq, raw = item
            head = f"{ts:.3f}\t{seq}\t"
            line, fallback = head + self.reducer.line(raw) + "\n", head + "{}\n"
        try:
            line.encode("utf-8")
        except UnicodeEncodeError:  # e.g. a lone surrogate from a JSON escape
            line = fallback
        if self._leaks(line):
            line = fallback
        return None if self._leaks(line) else line.encode("utf-8")

    def _write_all(self) -> None:
        """The writer: writes the queued lines in order until the end marker or the first failure, then closes."""
        try:
            while (item := self.q.get()) is not _END:
                data = self._line(item)
                if data is None:  # withheld: stop as after a failed write
                    break
                _stream_write(self.f, data)
        except Exception:  # the stream is best effort: stop using it, discard the rest
            pass
        finally:
            with contextlib.suppress(OSError):
                self.f.close()

    def finish(self) -> None:
        """No more lines: let the writer finish, waiting for it at most _DRAIN_S (it goes on in the background)."""
        if self.writer is not None:
            self.q.put(_END)
            self.writer.join(_DRAIN_S)


def _exec(cmd: list[str], req: Request, env: dict, argv_prompt: list[str] | None = None, *,
          who: str = "", done: Callable[[], None] | None = None) -> subprocess.CompletedProcess:
    """Runs cmd with the prompt on stdin, or cmd + argv_prompt, streaming its stdout events to the stream file.
    done() is called once, when the child and the reading of its pipes are over (or the spawn failed), before the
    stream writer is drained: what the call measures ends there. Inside an admitted call (_ADMITTED) the child
    gets the call's Popen arguments and the drain is left to the call, which drains after releasing its slot."""
    done = done or (lambda: None)
    admitted = _ADMITTED.get()
    stream = _Stream(req.log.with_suffix(".stream"), who, env)

    def finish() -> None:
        if admitted is None:
            stream.finish()
        else:
            admitted.drains.append(stream.finish)

    args = cmd + (argv_prompt or [])
    try:
        p = subprocess.Popen(args, cwd=req.cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, env=env,
                             **(admitted.popen_kwargs if admitted is not None else {}))
    except FileNotFoundError as e:
        done()
        finish()
        raise AgentError(f"{cmd[0]} is not installed", "unavailable") from e
    except BaseException:  # a Popen failure other than a missing binary (e.g. not executable) still ends the
        done()  # call's measurement and drains the stream writer before re-raising
        finish()
        raise
    out: list[str] = []
    err: list[str] = []
    failures: list[BaseException] = []

    def guarded(fn):
        def run():
            try:
                fn()
            except BaseException as e:  # re-raised by the caller, as subprocess.run would raise it
                failures.append(e)
        return run

    def feed():
        try:
            p.stdin.write("" if argv_prompt else req.prompt)
        except BrokenPipeError:
            pass
        finally:
            with contextlib.suppress(OSError):
                p.stdin.close()

    def pump_out():
        for line in p.stdout:
            out.append(line)
            stream.event(line[:-1] if line.endswith("\n") else line)

    def pump_err():
        for line in p.stderr:
            err.append(line)

    threads = [threading.Thread(target=guarded(fn), daemon=True) for fn in (feed, pump_out, pump_err)]
    for t in threads:
        t.start()
    deadline = time.monotonic() + req.timeout_s
    try:
        try:
            p.wait(timeout=req.timeout_s)
            for t in threads:
                t.join(max(0.0, deadline - time.monotonic()))
                if t.is_alive():
                    raise subprocess.TimeoutExpired(args, req.timeout_s)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
            for t in threads:
                t.join(_DRAIN_S)
            e = subprocess.TimeoutExpired(args, req.timeout_s, output="".join(list(out)), stderr="".join(list(err)))
            raise AgentError(f"{cmd[0]} timed out after {req.timeout_s}s", "timeout") from e
    except BaseException:
        if p.poll() is None:
            p.kill()
            p.wait()
        raise
    finally:
        done()
        finish()
        for t, pipe in zip(threads, (p.stdin, p.stdout, p.stderr)):
            if not t.is_alive():  # a pipe still read by a thread is left to it (closing could block on its lock)
                with contextlib.suppress(OSError):
                    pipe.close()
    if failures:
        raise failures[0]
    return subprocess.CompletedProcess(args, p.returncode, "".join(out), "".join(err))


_WARN_LOCK = threading.Lock()
_RECORD_WARNED = False


@dataclass
class _Admitted:
    """What an admitted headless call adds to its _exec: the child's Popen arguments (they keep the slot live in
    the child) and the stream drains, run by the call after its slot is released. Passed through a context
    variable so _exec keeps its signature."""
    popen_kwargs: dict
    drains: list[Callable[[], None]] = field(default_factory=list)


_ADMITTED: contextvars.ContextVar[_Admitted | None] = contextvars.ContextVar("_ADMITTED", default=None)


@contextlib.contextmanager
def _admission_slot(scope: str, start_limit: int, timeout_s: float):
    """Wait for an admission slot in `scope` and yield its Grant, or None when the admission bookkeeping failed
    and the call goes ahead without a slot. A wait past timeout_s is an AgentError of kind "timeout". An error
    while releasing the slot is warned about, never raised: it does not replace the call's own outcome."""
    slots = contextlib.ExitStack()
    try:
        grant = slots.enter_context(admission.slot(scope, start_limit=start_limit, timeout_s=timeout_s))
    except admission.Timeout as e:
        raise AgentError(str(e), "timeout") from e
    except OSError as e:
        _warn_record_error(e)
        grant = None
    try:
        yield grant
    finally:
        try:
            slots.close()
        except Exception as e:
            _warn_record_error(e)


def _report(scope: str, grant: admission.Grant | None, obs: modelfacts.Observation | None, ok: bool) -> None:
    """Report a call's outcome to its admission scope while its slot is still held; never raises. An overflow or
    rate limit counts as under load when another holder was live at grant time or is live now."""
    if grant is None:
        return
    try:
        under_load = False
        if obs is not None and (obs.overflow or obs.rate_limited):
            under_load = grant.others > 0
            if not under_load:
                try:
                    under_load = admission.holders(scope) - 1 > 0
                except Exception as e:
                    _warn_record_error(e)
        admission.report(scope, overflowed_under_load=under_load, ok=ok)
    except Exception as e:
        _warn_record_error(e)


def _warn_record_error(err: Exception) -> None:
    global _RECORD_WARNED
    warn = False
    with _WARN_LOCK:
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
                      stdout: str, concurrent: int, *, ok: bool) -> modelfacts.Observation | None:
    """Parse and record one observation; returns it, or None when parsing failed."""
    try:
        parser = getattr(modelfacts, parser_name)
        obs = parser(scope, model_id, outcome, stdout, at=time.time(), concurrent=concurrent)
        obs = dataclasses.replace(obs, ok=ok)
    except Exception as e:
        _warn_record_error(e)
        return None
    _record_fact(obs)
    return obs


def _as_text(v: str | bytes | None) -> str:
    if isinstance(v, bytes):
        return v.decode("utf-8", "replace")
    return v if isinstance(v, str) else ""


def _json_objects(stdout: str):
    """The stdout lines that are JSON objects, as (line, object)."""
    for line in stdout.split("\n"):
        try:
            d = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(d, dict):
            yield line, d


def _claude_result(stdout: str) -> tuple[str, dict] | None:
    """The last `stream-json` line of type "result", as (line, object)."""
    found = None
    for line, d in _json_objects(stdout):
        if d.get("type") == "result":
            found = (line, d)
    return found


def _only_auto_mode_unchecked(d: dict) -> bool:
    """A finished run with its structured answer whose only errors are tool calls auto mode could not check
    (they did not run; the model saw them refused and finished): not an error of the run."""
    errors = d.get("errors")
    return (d.get("subtype") == "success" and d.get("structured_output") is not None
            and isinstance(errors, list) and bool(errors)
            and all(isinstance(e, str) and "[auto_mode_unchecked]" in e for e in errors))


def _agy_result(stdout: str) -> dict | None:
    """The inner result object of the last `stream-json` line {"event": "result", "result": {...}}."""
    found = None
    for _, d in _json_objects(stdout):
        if d.get("event") == "result" and isinstance(d.get("result"), dict):
            found = d["result"]
    return found


def _facts_stdout(parser_name: str, stdout: str) -> str:
    """What the modelfacts parser of a runtime reads: one JSON object for claude and agy, the JSONL for codex."""
    if parser_name == "from_claude":
        r = _claude_result(stdout)
        return r[0] if r else ""
    if parser_name == "from_agy":
        a = _agy_result(stdout)
        return json.dumps(a) if a is not None else ""
    return stdout


def _write_log(path: Path, text: str) -> None:
    """The call log, created anew with mode 0600; a log the user cannot write fails as write_text would."""
    if os.path.lexists(path) and not os.access(path, os.W_OK):
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(path))
    try:
        fd = _create_private(path)
    except PermissionError as e:  # a directory that forbids replacing the log: write the existing one in place
        fd = _private_in_place(path, e)
    with os.fdopen(fd, "w") as f:
        f.write(text)


def _private_in_place(path: Path, err: PermissionError) -> int:
    """The existing regular file at path, made 0600 and emptied before anything is written; when there is no
    such file, err (what prevented replacing it) is raised."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_NOFOLLOW)
    except OSError:
        raise err from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise err
        os.fchmod(fd, 0o600)
        os.ftruncate(fd, 0)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _spawnable(command: str, cwd: Path, env: dict) -> bool:
    """Whether Popen(cwd=cwd, env=env) could execute `command`: a path is taken relative to cwd, a bare name is
    looked up on env's PATH, whose relative entries are relative to cwd too (the child resolves after chdir)."""
    def executable(p: str) -> bool:
        return os.path.isfile(p) and os.access(p, os.X_OK)

    if os.sep in command:
        return executable(os.path.join(cwd, command))
    # each entry is checked on its own: joining them into one PATH string would split a cwd that has a colon
    return any(executable(os.path.join(cwd, d, command)) for d in os.get_exec_path(env))


def _run_cli(model: Model, cmd: list[str], req: Request, env: dict, parser_name: str,
             parse_reply: Callable[[subprocess.CompletedProcess], Reply],
             argv_prompt: list[str] | None = None) -> Reply:
    """Run a headless CLI adapter in an admission slot of its scope and record one observation if the process
    started. The call reports to its scope before releasing the slot, and drains its stream writer after. A CLI
    that cannot be found or executed reaches no endpoint: its spawn fails as before, without taking a slot."""
    sc = modelfacts.scope(model)
    admitted = _Admitted({})
    runnable = _spawnable(cmd[0], req.cwd, env)
    try:
        with (_admission_slot(sc, model.concurrency, req.timeout_s) if runnable
              else contextlib.nullcontext()) as grant:
            if grant is not None:
                admitted.popen_kwargs = admission.child_kwargs(grant)
            token = _ADMITTED.set(admitted)
            try:
                return _run_admitted(model, cmd, req, env, parser_name, parse_reply, argv_prompt, sc, grant)
            finally:
                _ADMITTED.reset(token)
    finally:
        for drain in admitted.drains:
            drain()


def _run_admitted(model: Model, cmd: list[str], req: Request, env: dict, parser_name: str,
                  parse_reply: Callable[[subprocess.CompletedProcess], Reply], argv_prompt: list[str] | None,
                  sc: str, grant: admission.Grant | None) -> Reply:
    model_id = model.model_id or ""
    concurrent = grant.others if grant is not None else 0
    timed_out_err: AgentError | None = None
    t0 = time.monotonic()
    ended: list[float] = []

    def done() -> None:
        """The end of what this call measures (before its stream writer drains); later calls do nothing."""
        if not ended:
            ended.append(time.monotonic() - t0)

    obs: modelfacts.Observation | None = None
    ok = False
    try:
        try:
            p = _exec(cmd, req, env, argv_prompt=argv_prompt, who=model.name, done=done)
        except AgentError as err:
            if err.kind != "timeout":
                raise
            timed_out_err = err
        finally:
            done()  # only if _exec did not call it
        elapsed = ended[0]
        if timed_out_err is not None:
            cause = timed_out_err.__cause__
            stdout = _as_text(cause.stdout) if isinstance(cause, subprocess.TimeoutExpired) else ""
            stderr = _as_text(cause.stderr) if isinstance(cause, subprocess.TimeoutExpired) else ""
            outcome = modelfacts.Outcome(exit_code=None, timed_out=True, elapsed_s=elapsed, stderr=stderr)
            obs = _parse_and_record(parser_name, sc, model_id, outcome, _facts_stdout(parser_name, stdout),
                                    concurrent, ok=False)
            raise timed_out_err
        outcome = modelfacts.Outcome(exit_code=p.returncode, timed_out=False, elapsed_s=elapsed, stderr=p.stderr)
        try:
            # Written here (not in _exec) so a log-write error still records the started CLI call; cmd omits argv_prompt.
            req.log.parent.mkdir(parents=True, exist_ok=True)
            _write_log(req.log, f"$ {' '.join(cmd)}\n--- prompt\n{req.prompt}\n--- stdout\n{p.stdout}\n--- stderr\n{p.stderr}")
            reply = parse_reply(p)
            ok = True
            return reply
        finally:
            obs = _parse_and_record(parser_name, sc, model_id, outcome, _facts_stdout(parser_name, p.stdout),
                                    concurrent, ok=ok)
    finally:
        _report(sc, grant, obs, ok)


# ---------------------------------------------------------------- claude-code

# Explicit permissions for "edit", so a call never depends on a config dir's interactive defaultMode. Bash has no
# prefix: any command runs, and the OS sandbox (sandbox_settings: no network, writes only in the working and added
# dirs) alone limits what it reads, writes and reaches (D-0067, environment/S4). EDIT_DENIED is what stays refused
# even inside the sandbox: pushing or rewiring remotes and git config, credentials, privilege and remote shells.
# --strict-mcp-config: pipeline calls use no MCP servers; loading the user's MCP tool definitions cost ~78k extra
# tokens per request (measured 2026-12-09: 86k -> 8k context, $0.35 -> $0.03 for a trivial reviewer call).
# --tools: only the tools the access level needs; the full tool set is ~12k tokens of prefill per request on a
# self-hosted server (measured 2026-12-09: 20k -> 8k context, ~13s -> ~5s for a trivial call).
EDIT_TOOLS = "Read,Edit,Write,Glob,Grep,Bash,Skill"
EDIT_ALLOWED = ("Read", "Edit", "Write", "Glob", "Grep", "Bash")
EDIT_DENIED = (
    "Bash(git push*)", "Bash(git remote*)", "Bash(git config*)", "Bash(git credential*)",
    "Bash(sudo*)", "Bash(su *)", "Bash(ssh *)", "Bash(scp *)",
)
ACCESS_TOOLS = {"read": "Read,Grep,Glob", "probe": "Bash,Read,Grep,Glob"}

# Where a sandboxed command may still read under $HOME: language toolchains, never credentials or config.
TOOLCHAIN_READ = ("~/.local/bin", "~/.cache/uv", "~/.cargo", "~/.rustup", "~/go", "~/.nvm", "~/.npm", "~/.bun")
# Files the Read/Edit tools (which run outside the OS sandbox) must never open, even in an added directory.
SECRET_PATHS = ("~/.ssh/**", "~/.aws/**", "~/.gnupg/**", "~/.config/**", "~/.netrc", "~/.git-credentials", "**/.env",
                "**/.env.*", "**/*.env")


def _venv_read_paths() -> list[str]:
    """The LangGraph venv (AGEHA_VENV honoured), as the path langgraph_env.venv_dir() returns. Empty when it is
    home or an ancestor of home, or lies at or under a location in SECRET_PATHS (a `~/` entry, or a path
    component matching a `**/` glob entry): those are never readable, so such a venv stays unreadable (the
    implementer then lacks it, as before)."""
    v = langgraph_env.venv_dir()
    home = Path.home()
    if v == home or home.is_relative_to(v):
        return []
    globs = [s.removeprefix("**/") for s in SECRET_PATHS if s.startswith("**/")]
    places = [home / s.removeprefix("~/").removesuffix("/**") for s in SECRET_PATHS if s.startswith("~/")]
    if any(v.is_relative_to(p) for p in places) or any(fnmatch.fnmatchcase(c, g) for c in v.parts for g in globs):
        return []
    return [str(v)]


def _git_dirs(cwd: Path) -> tuple[list[str], list[str]]:
    """(read, write) git directories outside `cwd` that git needs to run in `cwd` (D-0067, environment/S3).

    read: the git common directory and the git dir; write: the git dir only when it differs from the common
    dir (a linked worktree's own admin dir, where git writes index.lock and HEAD); the common dir (objects and
    refs of every branch) is never writable. Entries inside `cwd` are dropped (already allowed). Not a git
    repository (or no git): both empty. Runs outside the sandbox, when the settings are built."""
    try:
        out = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--path-format=absolute", "--git-common-dir",
                              "--git-dir"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return [], []
    lines = out.stdout.splitlines()
    if out.returncode != 0 or len(lines) != 2:
        return [], []
    root = Path(cwd).resolve()
    common, gitdir = (Path(line).resolve() for line in lines)
    outside = [d for d in dict.fromkeys((common, gitdir)) if not d.is_relative_to(root)]
    read = [str(d) for d in outside]
    write = [str(gitdir)] if gitdir != common and gitdir in outside else []
    return read, write


def sandbox_settings(req: Request) -> dict:
    """Claude Code settings that confine an agent that runs commands (the implementer; a reviewer that probes).

    Its commands run in an OS sandbox (bubblewrap): no network, writes only in the working directory, the
    added directories and a linked worktree's own git admin dir, no reads under $HOME except those, the
    toolchains, the git common dir (so git status/diff/log run in any worktree, _git_dirs) and the LangGraph
    venv (read only, so `make verify` runs its python). failIfUnavailable: no sandbox, no run (the default would run unconfined).
    This sandbox is the boundary for Bash (autoAllowBashIfSandboxed): any command runs in it unasked, and only
    EDIT_DENIED stays refused.
    The Read/Edit tools are outside the sandbox: they may read only the working directories (by default they
    read anywhere, checked 2026-12-10), with deny rules for credentials and config besides. Why: the
    implementer runs arbitrary commands (python3, make) chosen by a model that reads untrusted text (specs,
    code, issue content); one injected instruction could otherwise read keys and send them anywhere
    (2026-12-10 survey: Claude Code, Codex, Copilot all confine their agents)."""
    git_read, git_write = _git_dirs(req.cwd)
    # Playwright's browsers, installed outside the sandbox from the lockfile (agentkit/deps.py)
    browsers = ["~/.cache/ms-playwright"] if (Path.home() / ".cache/ms-playwright").is_dir() else []
    allow = [str(req.cwd), *map(str, req.add_dirs), *TOOLCHAIN_READ, *browsers, *git_read, *_venv_read_paths(),
             *toolchain.detect(req.cwd, dict(os.environ)).read]
    filesystem: dict = {"denyRead": ["~/"], "allowRead": list(dict.fromkeys(allow))}
    if git_write:
        filesystem["allowWrite"] = git_write
    return {
        "sandbox": {"enabled": True, "failIfUnavailable": True, "allowUnsandboxedCommands": False,
                    "autoAllowBashIfSandboxed": True, "network": {"allowedDomains": []}, "filesystem": filesystem},
        "permissions": {"blockReadsOutsideWorkingDirectories": True,
                        "deny": [f"{tool}({p})" for p in SECRET_PATHS for tool in ("Read", "Edit")]},
    }


def with_toolchain_path(env: dict, req: Request) -> dict:
    """env with the repository's detected toolchain bins first on PATH, for a call that runs commands."""
    if req.access in ("edit", "probe") and (bins := toolchain.detect(req.cwd, env).path):
        env["PATH"] = os.pathsep.join((*bins, *([env["PATH"]] if env.get("PATH") else [])))
    return env


def read_settings(req: Request) -> dict:
    """Claude Code settings for a read-only call: confine reads to working directories, deny SECRET_PATHS, no hooks."""
    return {
        "permissions": sandbox_settings(req)["permissions"],
        "disableAllHooks": True,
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


def _learned_window(model: Model) -> int | None:
    """The context window learned for a model on its own endpoint (a window its server reported on overflow, else
    what its CLI stated), so Claude Code compacts there rather than at its own guess (models/S4); None when the
    model has no endpoint or nothing is learned."""
    if not model.endpoint:
        return None
    try:
        s = modelfacts.summary(modelfacts.scope(model))
    except (OSError, ValueError):
        return None
    w = s.error_n_ctx or s.stated_context_window
    return w if isinstance(w, int) and w > 0 else None


def _claude_code_args(model: Model, req: Request, permission_mode: str, extra_settings: dict | None = None) -> list[str]:
    """Flags shared by a headless call and an interactive session in a pane."""
    cmd = ["--strict-mcp-config"]
    if req.system:
        cmd += ["--append-system-prompt", req.system]
    if req.access == "edit":
        cmd += ["--tools", EDIT_TOOLS, "--permission-mode", permission_mode, "--allowedTools", ",".join(EDIT_ALLOWED),
                "--disallowedTools", ",".join(EDIT_DENIED)]
    else:
        tools = ACCESS_TOOLS[req.access] + (",WebSearch" if req.web else "")
        cmd += ["--tools", tools, "--allowedTools", tools]
    if req.browser:
        from . import browser  # browser imports this module
        if browser.available(req.cwd):
            cfg = req.log.with_suffix(".mcp.json")
            cfg.parent.mkdir(parents=True, exist_ok=True)
            cfg.write_text(json.dumps(browser.mcp_config(req.cwd, req.log.parent / "browser")))
            i = cmd.index("--allowedTools") + 1
            cmd[i] = ",".join((cmd[i], *(browser.OPERATE if req.browser == "operate" else browser.LOOK)))
            cmd += ["--mcp-config", str(cfg)]
    for d in req.add_dirs:
        cmd += ["--add-dir", str(d)]
    window = _learned_window(model)
    extra = ({"autoCompactWindow": window} if window else {}) | (extra_settings or {})
    if req.access in ("edit", "probe"):
        cmd += ["--settings", json.dumps({**sandbox_settings(req), **extra})]
    elif req.access == "read":
        cmd += ["--settings", json.dumps({**read_settings(req), **extra})]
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
    env = with_toolchain_path(claude_code_env(model, req.thinking_budget, child_env()), req)
    if req.access == "read":
        env.pop("CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD", None)

    def _parse(p: subprocess.CompletedProcess) -> Reply:
        found = _claude_result(p.stdout)
        if found is None:
            # Classified on stderr only: claude-code's stdout is the stream of model events (assistant text,
            # tool calls), not a status line. Model text may mention a limit ("you hit your rate limit") and
            # must neither decide the kind nor be unmasked into the message; the limit's own words come
            # on stderr.
            out = p.stderr.strip()
            raise AgentError(f"{model.name} exited {p.returncode} without a JSON result; see {req.log}"
                             + (f": {out[-300:]}" if limited(out) else ""),  # the limit's own words say when it is back
                             "rate_limited" if limited(out) else "agent_error")
        d = found[1]
        if d.get("is_error") and not _only_auto_mode_unchecked(d):
            text = str(d.get("result"))
            errors = d.get("errors")
            extra = "\n".join(e for e in errors if isinstance(e, str)) if isinstance(errors, list) else ""
            # classified on the result text when it is a non-empty string, else on `errors` (a limit stated only
            # there: its own words say when it is back), else on the result text as before
            said = d["result"] if isinstance(d.get("result"), str) and d["result"] else extra or text
            if "output token maximum" in text or "max_output_tokens" in text:  # on the result text only
                kind, shown = "output_cap", text
            elif limited(said):
                kind, shown = "rate_limited", said
            else:
                kind, shown = "agent_error", text
            raise AgentError(f"{model.name} reported an error: {shown[:500]}; see {req.log}", kind)
        usage = {k: d.get(k) for k in ("usage", "total_cost_usd", "duration_ms", "duration_api_ms", "num_turns")}
        tracing.annotate(**tracing.usage_attrs(usage), **tracing.metadata(agent_session=d.get("session_id")))
        return Reply(d.get("session_id"), d.get("result") or "", d.get("structured_output"), str(req.log), usage)

    return _run_cli(model, cmd, req, env, "from_claude", _parse)


def claude_code_pane(model: Model, req: Request) -> Reply:
    """The implementer as an interactive session in a pane (agentkit/panes.py): same tools, permissions and
    sandbox as headless: any command runs inside the OS sandbox, which is the boundary; EDIT_DENIED (and any
    tool not allowed) is refused without asking (dontAsk)."""
    assert req.pane is not None
    done = req.log.with_suffix(".stop.json")
    req.log.parent.mkdir(parents=True, exist_ok=True)
    cmd = [model.command(), *_claude_code_args(model, req, "dontAsk", panes.stop_hook(done)), "--", req.prompt]
    req.log.write_text(f"$ {' '.join(cmd[:-1])} PROMPT\n--- prompt\n{req.prompt}\n--- interactive, in a Rex pane\n")
    env = with_toolchain_path(claude_code_env(model, req.thinking_budget, child_env()), req)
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
    with _admission_slot(sc, model.concurrency, req.timeout_s) as grant:
        started = time.time()
        handed = False
        ok = False
        in_tok: int | None = None
        out_tok: int | None = None
        elapsed = 0.0
        concurrent = grant.others if grant is not None else 0
        try:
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
                _report(sc, grant, None, ok)  # a pane shows no overflow or rate limit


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
        d = _agy_result(p.stdout)
        if p.returncode != 0 or d is None:
            detail = (p.stderr or p.stdout).strip()[-300:]
            extra = d.get("error") if d is not None and isinstance(d.get("error"), str) else ""
            # classified on stderr followed by the terminal result's error (a status label in one, its code in
            # the other still reads as a limit). stderr is stripped and the two are joined by a single space:
            # the space keeps a bare code's word boundary when the other side starts with a letter
            # ("HTTP 429" + "Too many requests"), while stripping keeps a trailing label within the classifier's
            # few-non-word-char allowance of the code ("status: " + "429", not "status:\n" + " " + "429").
            raise AgentError(f"{model.name} exited {p.returncode}: {detail}",
                             "rate_limited" if limited(p.stderr.strip() + " " + extra) else "unavailable")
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
# Runtimes whose adapter enforces read-only for access "read": no write or command tools,
# reads confined to working directories with credential deny rules, and no hooks.
READ_ONLY = frozenset({"claude-code"})


def call(model: Model, req: Request) -> Reply:
    if model.runtime not in RUNTIMES:
        raise AgentError(f"model {model.name} has unknown runtime {model.runtime!r}", "unavailable")
    return RUNTIMES[model.runtime](model, req)
