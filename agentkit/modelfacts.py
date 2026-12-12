"""What each call reports, kept per scope: usage, stated limits, overflow errors (observation only).

ageha runs on a Linux client and may reach models anywhere (a hosted API, or a local model served from
another computer), so it cannot rely on configuring servers: it learns limits from what each call reports.
This module is observation only. The pure parsers turn one call's report (stdout, stderr, exit code,
timeout) into an Observation; `scope(model)` names where capacity is shared; the store keeps observations
per scope in one JSONL file per scope. Later steps take decisions (admission, task size) from the store.
No inference is drawn here (no shared capacity, no effective context) and no decision is made: the module
keeps raw facts and counts.

These are per-scope observations, not per-task events, so they live in their own JSONL store
(AGEHA_FACTS_DIR) rather than the event log (agentkit/events.py), which keeps one line per task.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import statistics
import time
import urllib.parse
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .registry import Model

# Maximum wait for a scope file lock before giving up. A starting value (D-0044) until the tunables registry
# learns it (roadmap lifecycle/S4).
FACTS_LOCK_WAIT_S = 2.0
# Pause between non-blocking lock attempts. A starting value (D-0044) until the tunables registry learns it
# (roadmap lifecycle/S4).
FACTS_LOCK_RETRY_S = 0.05


@dataclass(frozen=True)
class Outcome:
    """What the caller saw of one call: measured, not interpreted."""
    exit_code: int | None  # None = killed or timed out
    timed_out: bool
    elapsed_s: float       # monotonic, measured by the caller
    stderr: str


@dataclass(frozen=True)
class Observation:
    """One call's report. Raw facts and counts; a limit is a fact about the model only on an exact
    model-id match, and stated (CLI) and error (reported) limits never merge (G3)."""
    scope: str
    at: float
    ok: bool
    input_tokens: int | None
    output_tokens: int | None
    elapsed_s: float
    stated_context_window: int | None   # what a CLI states on success
    stated_max_output_tokens: int | None
    overflow: bool
    error_n_ctx: int | None             # from an overflow error
    error_prompt_tokens: int | None
    rate_limited: bool
    concurrent: int = 0                 # other same-scope calls in flight when this one started


@dataclass(frozen=True)
class Summary:
    """Counts and latest values over a scope's observations; "latest" means latest in append order."""
    calls: int
    failures: int
    overflows: int
    overflows_alone: int                # overflows with concurrent == 0
    overflows_concurrent: int           # overflows with concurrent > 0
    rate_limits: int
    stated_context_window: int | None
    stated_context_at: float | None
    stated_max_output_tokens: int | None
    stated_max_output_at: float | None
    error_n_ctx: int | None
    error_at: float | None
    output_tps: float | None            # median of output_tokens / elapsed_s over ok observations
    last_at: float | None
    median_elapsed_s: float | None = None


def scope(model: Model) -> str:
    """Where capacity is shared: `<runtime>:<host>:<port>` for an endpoint model (the host and port
    adapters/anthropic_proxy.py connects to: urlsplit hostname and port or 80), else `<runtime>:<name>`."""
    if model.endpoint:
        try:
            up = urllib.parse.urlsplit(model.endpoint)
            port = up.port or 80
        except ValueError:
            return f"{model.runtime}:{model.name}"
        host = up.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        return f"{model.runtime}:{host}:{port}"
    return f"{model.runtime}:{model.name}"


# ---------------------------------------------------------------- parsers (pure, never raising, G1)

def _int(v: object) -> int | None:
    """A JSON integer; bool is not one (it is an int subclass), and what is not an integer stays None."""
    return v if type(v) is int else None


def _dict(v: object) -> dict | None:
    return v if isinstance(v, dict) else None


def _json_object(text: object) -> dict | None:
    """The whole text as a JSON object; None when it is not one (never raises, G1)."""
    if not isinstance(text, str):
        return None
    try:
        v = json.loads(text)
    except (ValueError, RecursionError):  # garbage text, or nesting beyond the interpreter's recursion
        return None
    return v if isinstance(v, dict) else None


_PROMPT_TOO_LONG = re.compile(r"prompt is too long:\s*(\d+)\s*tokens\s*>\s*(\d+)\s*maximum")
_HTTP_429 = re.compile(r'(?:HTTP/[0-9.]+\s+|[Ss]tatus\s*:?\s*|"code"\s*:\s*|Error:?\s+|^\s*)429(?![0-9])',
                       re.MULTILINE)
_RATE_WORDS = ("rate_limit", "Rate limit", "rate limit", "Too Many Requests")


def _llama_overflow(text: str) -> tuple[int | None, int | None] | None:
    """A llama.cpp context error (measured): a JSON object, possibly embedded in other text such as
    `API Error: 400 {...}`, whose type (top level or under `error`) is exceed_context_size_error.
    Returns (n_ctx, n_prompt_tokens) read from the dict that holds the type, or None."""
    decoder = json.JSONDecoder()
    for i, ch in enumerate(text):
        if ch != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(text, i)
        except (ValueError, RecursionError):
            continue
        if not isinstance(obj, dict):
            continue
        for node in (obj, _dict(obj.get("error"))):
            if node is not None and node.get("type") == "exceed_context_size_error":
                return _int(node.get("n_ctx")), _int(node.get("n_prompt_tokens"))
    return None


def error_facts(text: str) -> dict:
    """What one error text says: overflow (with n_ctx / prompt tokens when it states them) and rate
    limiting. Only the recognized shapes count (llama.cpp measured, Anthropic documented, HTTP 429);
    anything else stays False / None. Never raises (G1)."""
    if not isinstance(text, str):
        text = ""
    overflow = False
    n_ctx = prompt_tokens = None
    found = _llama_overflow(text)
    if found is not None:
        overflow, (n_ctx, prompt_tokens) = True, found
    if "Context size has been exceeded" in text:
        overflow = True
    if m := _PROMPT_TOO_LONG.search(text):
        overflow = True
        if prompt_tokens is None:
            prompt_tokens = int(m.group(1))
        if n_ctx is None:
            n_ctx = int(m.group(2))
    if "context_length_exceeded" in text:
        overflow = True
    rate_limited = bool(_HTTP_429.search(text)) or any(w in text for w in _RATE_WORDS)
    return {"overflow": overflow, "n_ctx": n_ctx, "prompt_tokens": prompt_tokens,
            "rate_limited": rate_limited}


def _facts(*texts: object) -> dict:
    """error_facts over each text, OR-ed: any recognized overflow or rate limit counts, and the numbers
    come from the first text that has them (report before stderr)."""
    merged = {"overflow": False, "n_ctx": None, "prompt_tokens": None, "rate_limited": False}
    for t in texts:
        f = error_facts(t)
        merged["overflow"] = merged["overflow"] or f["overflow"]
        merged["rate_limited"] = merged["rate_limited"] or f["rate_limited"]
        if merged["n_ctx"] is None:
            merged["n_ctx"] = f["n_ctx"]
        if merged["prompt_tokens"] is None:
            merged["prompt_tokens"] = f["prompt_tokens"]
    return merged


def _observation(scope: str, outcome: Outcome, at: float, concurrent: int, ok: bool,
                 input_tokens: int | None, output_tokens: int | None,
                 stated_context: int | None, stated_max_output: int | None, facts: dict) -> Observation:
    return Observation(scope=scope, at=at, ok=ok, input_tokens=input_tokens, output_tokens=output_tokens,
                 elapsed_s=outcome.elapsed_s, stated_context_window=stated_context,
                 stated_max_output_tokens=stated_max_output, overflow=facts["overflow"],
                 error_n_ctx=facts["n_ctx"], error_prompt_tokens=facts["prompt_tokens"],
                 rate_limited=facts["rate_limited"], concurrent=concurrent)


def from_claude(scope: str, model_id: str, outcome: Outcome, stdout: str, *, at: float,
                concurrent: int = 0) -> Observation:
    """Claude Code's `-p --output-format json` result object (measured 2026-12-10)."""
    if not isinstance(stdout, str):
        stdout = ""
    model_id = model_id if isinstance(model_id, str) else ""
    d = _json_object(stdout)
    ok = d is not None and outcome.exit_code == 0 and not outcome.timed_out and d.get("is_error") is False
    usage = _dict(d.get("usage")) if d is not None else None
    input_tokens = _int(usage.get("input_tokens")) if usage is not None else None
    output_tokens = _int(usage.get("output_tokens")) if usage is not None else None
    stated_cw = stated_mox = None
    if ok:
        # A limit is attributed to the model only on an exact model-id match (G3); a failed call states nothing.
        model_usage = _dict(d.get("modelUsage"))
        entry = _dict(model_usage.get(model_id)) if model_usage is not None and model_id else None
        if entry is not None:
            stated_cw = _int(entry.get("contextWindow"))
            stated_mox = _int(entry.get("maxOutputTokens"))
    texts = [d.get("result")] if d is not None and d.get("is_error") is True else []
    return _observation(scope, outcome, at, concurrent, ok, input_tokens, output_tokens,
                        stated_cw, stated_mox, _facts(*texts, outcome.stderr))


def from_codex(scope: str, model_id: str, outcome: Outcome, stdout: str, *, at: float,
               concurrent: int = 0) -> Observation:
    """codex-cli's `exec --json` stream (measured with codex-cli 0.174.0): JSONL, one event per line;
    lines that are not JSON objects are skipped. exec does not state limits, so they stay None."""
    if not isinstance(stdout, str):
        stdout = ""
    turn_completed = turn_failed = error_event = False
    last_usage = None
    error_texts = []
    for line in stdout.split("\n"):  # "\n" only: U+2028 and friends may sit inside a JSON string
        d = _json_object(line)
        if d is None:
            continue
        t = d.get("type")
        if t == "turn.completed":
            turn_completed = True
            last_usage = _dict(d.get("usage"))
        elif t == "turn.failed":
            turn_failed = True
            err = d.get("error")
            if isinstance(err, dict) and isinstance(err.get("message"), str):
                error_texts.append(err["message"])
        elif t == "error":
            error_event = True
            if isinstance(d.get("message"), str):
                error_texts.append(d["message"])
    ok = (turn_completed and not turn_failed and not error_event
          and outcome.exit_code == 0 and not outcome.timed_out)
    input_tokens = _int(last_usage.get("input_tokens")) if last_usage is not None else None
    output_tokens = _int(last_usage.get("output_tokens")) if last_usage is not None else None
    return _observation(scope, outcome, at, concurrent, ok, input_tokens, output_tokens,
                        None, None, _facts(*error_texts, outcome.stderr))


def from_agy(scope: str, model_id: str, outcome: Outcome, stdout: str, *, at: float,
             concurrent: int = 0) -> Observation:
    """agy's `--output-format json` object. It does not state limits, so they stay None."""
    if not isinstance(stdout, str):
        stdout = ""
    d = _json_object(stdout)
    ok = d is not None and outcome.exit_code == 0 and not outcome.timed_out and d.get("status") == "SUCCESS"
    usage = _dict(d.get("usage")) if d is not None else None
    input_tokens = _int(usage.get("input_tokens")) if usage is not None else None
    output_tokens = _int(usage.get("output_tokens")) if usage is not None else None
    texts = []
    if d is not None:
        err = d.get("error")
        if isinstance(err, str):
            texts.append(err)
        elif isinstance(err, dict) and isinstance(err.get("message"), str):
            texts.append(err["message"])
        if not ok and isinstance(d.get("response"), str):
            texts.append(d["response"])
    return _observation(scope, outcome, at, concurrent, ok, input_tokens, output_tokens,
                        None, None, _facts(*texts, outcome.stderr))


# ---------------------------------------------------------------- store (one JSONL file per scope, G4)

def root() -> Path:
    """$AGEHA_FACTS_DIR if set, else the XDG state dir; read on every call so the environment wins."""
    return Path(os.environ.get("AGEHA_FACTS_DIR")
                or Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "ageha" / "facts")


def _file(scope: str) -> Path:
    """One file per scope, whatever characters the scope contains: its hash is the name."""
    return root() / (hashlib.sha256(scope.encode("utf-8", "surrogateescape")).hexdigest()[:32] + ".jsonl")


def record(obs: Observation) -> None:
    """Append one record. Under an exclusive non-blocking lock (retried up to FACTS_LOCK_WAIT_S): a torn
    previous line is closed with a newline, then the record is written as one JSON object plus a newline
    in a single write, so a torn write can only truncate the last line, never a whole record (G4). The lock
    covers the write and flush only; fsync runs after the lock is released, still before record() returns."""
    path = _file(obs.scope)
    path.parent.mkdir(parents=True, exist_ok=True)
    # ensure_ascii keeps the line pure ASCII: lone surrogates and Unicode line separators (U+2028 and
    # friends) are escaped, so no scope or report text can break the newline framing or the encoding.
    line = (json.dumps(asdict(obs), ensure_ascii=True) + "\n").encode("ascii")
    with path.open("ab+") as f:
        start = time.monotonic()
        deadline = start + FACTS_LOCK_WAIT_S
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as e:
                now = time.monotonic()
                remaining = deadline - now
                if remaining <= 0:
                    waited = now - start
                    raise TimeoutError(f"could not lock {path} after {waited:.2f}s") from e
                time.sleep(min(FACTS_LOCK_RETRY_S, remaining))
        try:
            size = f.seek(0, os.SEEK_END)  # the size under the lock: open may predate another writer's torn line
            if size > 0:
                f.seek(size - 1)
                if f.read(1) != b"\n":
                    f.write(b"\n")  # close a torn earlier line so every line stays one record
            f.write(line)
            f.flush()
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)
        os.fsync(f.fileno())  # after the unlock: framing needs only the write; holding the lock across it starved writers


def scopes() -> list[str]:
    """Every scope that has a store file, read from each file's first valid record, sorted."""
    d = root()
    if not d.is_dir():
        return []
    found: set[str] = set()
    for path in d.glob("*.jsonl"):
        if not path.is_file():
            continue
        try:
            with path.open("rb") as f:
                for raw in f:
                    try:
                        obj = json.loads(raw.decode("utf-8", "replace"))
                    except (ValueError, RecursionError):
                        continue
                    if not isinstance(obj, dict):
                        continue
                    sc = obj.get("scope")
                    if isinstance(sc, str) and _file(sc).name == path.name and _valid(sc, obj) is not None:
                        found.add(sc)
                        break
        except OSError:
            continue
    return sorted(found)


def load(scope: str, last: int = 200) -> list[Observation]:
    """The last `last` valid records of the scope, in append order (last <= 0 -> [], missing -> []).
    A line is valid when it is a JSON object, its scope matches, and every field has its declared type;
    anything else is skipped, so a torn last line never hides the records after it (G4)."""
    if last <= 0:
        return []
    path = _file(scope)
    if not path.is_file():
        return []
    out: list[Observation] = []
    for line in path.read_text(encoding="utf-8", errors="replace").split("\n"):  # "\n" only, see from_codex
        try:
            d = json.loads(line)
        except (ValueError, RecursionError):
            continue
        obs = _valid(scope, d)
        if obs is not None:
            out.append(obs)
    return out[-last:]


_INT_FIELDS = ("input_tokens", "output_tokens", "stated_context_window",
               "stated_max_output_tokens", "error_n_ctx", "error_prompt_tokens")
_BOOL_FIELDS = ("ok", "overflow", "rate_limited")
_NUM_FIELDS = ("at", "elapsed_s")


def _valid(scope: str, d: object) -> Observation | None:
    """The record as an Observation, or None when it is not one: wrong scope, a missing field, or a
    field of the wrong type. A JSON int and only one (bool is not an int here); at and elapsed_s are
    int or float, not bool."""
    if not isinstance(d, dict) or d.get("scope") != scope:
        return None
    for name in _INT_FIELDS:
        if name not in d or (d[name] is not None and type(d[name]) is not int):
            return None
    for name in _BOOL_FIELDS:
        if type(d.get(name)) is not bool:
            return None
    for name in _NUM_FIELDS:
        if type(d.get(name)) not in (int, float):
            return None
    if type(d.get("concurrent", 0)) is not int:
        return None
    return Observation(
        scope=d["scope"], at=d["at"], ok=d["ok"], input_tokens=d["input_tokens"],
        output_tokens=d["output_tokens"], elapsed_s=d["elapsed_s"],
        stated_context_window=d["stated_context_window"],
        stated_max_output_tokens=d["stated_max_output_tokens"], overflow=d["overflow"],
        error_n_ctx=d["error_n_ctx"], error_prompt_tokens=d["error_prompt_tokens"],
        rate_limited=d["rate_limited"], concurrent=d.get("concurrent", 0))


def summary(scope: str) -> Summary:
    """Counts and latest values over load(scope); "latest" means latest in append order."""
    obs = load(scope)
    stated_cw = stated_cw_at = stated_mox = stated_mox_at = None
    err = err_at = last_at = None
    rates: list[float] = []
    for o in obs:
        if o.stated_context_window is not None:
            stated_cw, stated_cw_at = o.stated_context_window, o.at
        if o.stated_max_output_tokens is not None:
            stated_mox, stated_mox_at = o.stated_max_output_tokens, o.at
        if o.error_n_ctx is not None:
            err, err_at = o.error_n_ctx, o.at
        last_at = o.at
        if o.ok and o.output_tokens is not None and o.elapsed_s > 0:
            rates.append(o.output_tokens / o.elapsed_s)
    return Summary(
        calls=len(obs), failures=sum(1 for o in obs if not o.ok),
        overflows=sum(1 for o in obs if o.overflow),
        overflows_alone=sum(1 for o in obs if o.overflow and o.concurrent == 0),
        overflows_concurrent=sum(1 for o in obs if o.overflow and o.concurrent > 0),
        rate_limits=sum(1 for o in obs if o.rate_limited),
        stated_context_window=stated_cw, stated_context_at=stated_cw_at,
        stated_max_output_tokens=stated_mox, stated_max_output_at=stated_mox_at,
        error_n_ctx=err, error_at=err_at,
        output_tps=statistics.median(rates) if rates else None, last_at=last_at,
        median_elapsed_s=statistics.median(float(o.elapsed_s) for o in obs) if obs else None)
