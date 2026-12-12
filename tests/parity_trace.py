"""Parity trace tool for the task pipeline (pipeline-graph/S2).

Traces every BASELINE_SCENARIO_EVENTS scenario (as EventSequenceParityTest runs it) and every checked-in
eval case in evals/cases/*.json (via evals.replay), twice each with isolated temp dirs and empty facts dirs.
Normalises run-specific values and hashes each trace (whole and per section).

Run from the repository root with the `ageha setup` venv:
    python3 tests/parity_trace.py
Prints `{run_name: {"digest": hex, "sections": {section: hex}}}` as JSON (`sort_keys=True`) to stdout and
exits 0. If any run's two traces differ after normalisation, writes the mismatch diagnostic to stderr and
exits 1.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
CASES_DIR = ROOT / "evals" / "cases"

SECTIONS = ("calls", "records", "events", "tasks", "exit_codes", "outputs")

# The only run-specific values the trace normalisation replaces; nothing else is rewritten.
PARITY_NORMALISATION = {
    # paths, replaced longest first wherever they occur (raw and resolved form)
    "paths": ("<BASE>", "<FACTS>", "<ROOT>", "<TMPDIR>"),
    # the random part of a temp directory agentkit creates outside <BASE> (mkdtemp/TemporaryDirectory names)
    "temp_name": r"(<TMPDIR>/(?:tmp|(?:[A-Za-z0-9_.]+-)+))[a-z0-9_]{8}(?![A-Za-z0-9_])",
    "temp_placeholder": "<TMP>",
    # task ids (T1, T2, ... in order of first appearance in the event log), wherever they occur
    "task_id_placeholder": "T{}",
    # 40-hex tokens that are commit SHAs of the run (<SHA1>, <SHA2>, ... in order of first appearance); a tree or
    # blob SHA depends only on content, is stable between runs and stays verbatim
    "sha": r"(?<![0-9a-f])[0-9a-f]{40}(?![0-9a-f])",
    "sha_placeholder": "<SHA{}>",
    # abbreviated SHAs (7 to 39 hex digits) that are the prefix of exactly one commit SHA of the run
    # keep their displayed length: <SHAn:k> (k = number of hex digits shown, e.g. main@<SHA1:8>)
    "short_sha": r"(?<![0-9A-Za-z])[0-9a-f]{7,39}(?![0-9A-Za-z])",
    "short_sha_placeholder": "<SHA{}:{}>",
    # task.json keys dropped (top level of each task record)
    "task_json_keys_dropped": ("created", "updated", "pid"),
    # agent session ids: the value of these keys, anywhere in the trace
    "session_keys": ("implementer_session", "session"),
    "session_placeholder": "<SESSION>",
    # further run-specific values found by tracing a run twice: (regex, replacement)
    "extra_patterns": (),
    # the `agent-task` process id in the payload of these event types
    "event_payload_keys_replaced": {"task_started": ("pid",)},
    "pid_placeholder": "<PID>",
}

_WRAPPER_VARS = {
    "implement": "AGENTKIT_IMPLEMENTER",
    "claude": "AGENTKIT_CLAUDE",
    "codex": "AGENTKIT_CODEX",
    "agy": "AGENTKIT_AGY",
}
_VENDORS = ("codex", "agy")
# the caller's report file and tab: a traced run never sees them (as RepoFixture drops them for the scenarios),
# so it can neither overwrite the caller's report nor act on its tab
CALLER_VARS = ("AGEHA_REPORT", "AGEHA_IN_TAB", "AGEHA_CALLER_PID")
_RECORD_PATTERNS = ("prompt-*-*.txt", "argv-*-*.json", "*-prompt-*.txt", "*-argv-*.json")

_LOGGING_WRAPPER = '''#!{python}
import fcntl, json, os, sys, tempfile
NAME = {name!r}
ORIG = {orig!r}
data = sys.stdin.buffer.read()
with open(os.path.join(ORIG, "calls.jsonl"), "a", encoding="utf-8") as log:
    fcntl.flock(log, fcntl.LOCK_EX)
    log.write(json.dumps({{"name": NAME, "argv": sys.argv[1:],
                          "stdin": data.decode("utf-8", "surrogateescape")}}) + "\\n")
    log.flush()
fd, _ = tempfile.mkstemp(dir=ORIG, prefix="stdin-")
view = memoryview(data)
while view:
    view = view[os.write(fd, view):]
os.lseek(fd, 0, os.SEEK_SET)
os.dup2(fd, 0)
os.close(fd)
target = os.path.join(ORIG, NAME)
os.execv(target, [sys.argv[0], *sys.argv[1:]])
'''


class TraceMismatchError(RuntimeError):
    """Two consecutive traces of the same run differed after normalisation."""


def _ensure_paths() -> None:
    for p in (str(HERE), str(ROOT)):
        if p not in sys.path:
            sys.path.insert(0, p)


def _test_graph():
    if "test_graph" in sys.modules:
        return sys.modules["test_graph"]
    if "tests.test_graph" in sys.modules:
        return sys.modules["tests.test_graph"]
    _ensure_paths()
    import test_graph
    return test_graph


def covered_cases() -> list[Path]:
    """Checked-in eval cases under ROOT/evals/cases (never from evals.CASES or AGEHA_EVALS_DIR)."""
    return sorted(CASES_DIR.glob("*.json"))


def _swap_wrappers(bin_dir: Path) -> None:
    """Move each fixture wrapper to <BASE>/orig-bin unchanged and put a logging wrapper at its own path."""
    orig = bin_dir.parent / "orig-bin"
    orig.mkdir()
    for name in _WRAPPER_VARS:
        os.replace(bin_dir / name, orig / name)
        w = bin_dir / name
        w.write_text(_LOGGING_WRAPPER.format(python=sys.executable, name=name, orig=str(orig)))
        w.chmod(0o755)


def _recording_run(original, log: list):
    """subprocess.run that delegates unchanged and records each `agent-task` process's result."""
    def run(*args, **kwargs):
        result = original(*args, **kwargs)
        argv = args[0] if args else kwargs.get("args")
        if isinstance(argv, (list, tuple)) and argv and str(argv[0]).endswith("bin/agent-task"):
            log.append({"returncode": result.returncode, "stdout": result.stdout, "stderr": result.stderr,
                        "env": kwargs.get("env")})
        return result
    return run


def _wrapper_models(base: Path, env: dict) -> dict[str, str]:
    """Wrapper name -> the registry profile whose command_env points at <BASE>/bin/<name> (one-to-one)."""
    if Path(env["AGEHA_MODELS_OVERLAY"]).exists():
        raise AssertionError(f"models overlay exists: {env['AGEHA_MODELS_OVERLAY']}")
    profiles = json.loads(Path(env["AGEHA_REGISTRY"]).read_text())["models"]
    command_envs = [p.get("command_env") for p in profiles.values()]
    if not all(command_envs) or len(set(command_envs)) != len(command_envs):
        raise AssertionError(f"registry profiles must each have their own command_env: {command_envs}")
    for name, var in _WRAPPER_VARS.items():
        if env.get(var) != str(base / "bin" / name):
            raise AssertionError(f"{var} is {env.get(var)!r}, not the fixture's {base / 'bin' / name}")
    if len({env[var] for var in _WRAPPER_VARS.values()}) != len(_WRAPPER_VARS):
        raise AssertionError("the wrapper variables do not point at distinct paths")
    mapping = {}
    for name in _WRAPPER_VARS:
        hits = [m for m, p in profiles.items() if env.get(p["command_env"]) == str(base / "bin" / name)]
        if len(hits) != 1:
            raise AssertionError(f"wrapper {name} maps to profiles {hits}, not exactly one")
        mapping[name] = hits[0]
    if len(set(mapping.values())) != len(mapping):
        raise AssertionError(f"wrapper-to-profile mapping is not one-to-one: {mapping}")
    return mapping


def _call_log(path: Path, models: dict[str, str]) -> list[dict]:
    lines = [json.loads(ln) for ln in path.read_text().splitlines()] if path.is_file() else []
    ordered: list[dict] = []
    i = 0
    while i < len(lines):
        j = i
        while j < len(lines) and lines[j]["name"] in _VENDORS:
            j += 1
        if j > i:  # concurrent extra reviewers: a run of vendor calls has no defined order
            ordered += sorted(lines[i:j], key=lambda c: (c["name"], c["stdin"], json.dumps(c["argv"])))
            i = j
        else:
            ordered.append(lines[i])
            i += 1
    return [{"name": c["name"], "model": models[c["name"]], "argv": c["argv"], "stdin": c["stdin"]} for c in ordered]


def _collect(base: Path, env: dict, cli: list) -> tuple[dict, list[str]]:
    """The raw trace of one covered run, and its task ids in order of first appearance."""
    models = _wrapper_models(base, env)
    state, fake = Path(env["AGENTKIT_STATE_DIR"]), Path(env["FAKE_DIR"])
    records = {p.name: p.read_text() for p in sorted(fake.iterdir())
               if any(fnmatch.fnmatchcase(p.name, pat) for pat in _RECORD_PATTERNS)}
    db = state / "events.db"
    order: list[str] = []
    rows: list = []
    if db.is_file():
        with closing(sqlite3.connect(db)) as con:
            order = [r[0] for r in con.execute("SELECT task_id FROM events GROUP BY task_id ORDER BY MIN(rowid)")]
            for tid in order:
                rows += [[tid, seq, type_, json.loads(payload)] for seq, type_, payload in con.execute(
                    "SELECT seq, type, payload FROM events WHERE task_id = ? ORDER BY seq", (tid,))]
    tasks = []
    for tid in order:
        f = state / "tasks" / tid / "task.json"
        tasks.append(json.loads(f.read_text()) if f.is_file() else None)
    trace = {
        "calls": _call_log(base / "orig-bin" / "calls.jsonl", models),
        "records": records,
        "events": rows,
        "tasks": tasks,
        "exit_codes": [c["returncode"] for c in cli],
        "outputs": [{"stdout": c["stdout"], "stderr": c["stderr"]} for c in cli],
    }
    return trace, order


def _repositories(base: Path) -> list[Path]:
    """The run's git repositories: every directory under its temp base that holds a `.git`."""
    found = []
    for dirpath, dirnames, filenames in os.walk(base):
        if ".git" in dirnames or ".git" in filenames:
            found.append(Path(dirpath))
        dirnames[:] = sorted(d for d in dirnames if d != ".git")
    return found


def commit_shas(trace: dict, base: Path) -> set[str]:
    """The 40-hex tokens of the raw `trace` that are commits in one of the run's repositories (while they exist)."""
    tokens = set(re.findall(PARITY_NORMALISATION["sha"], json.dumps(trace, ensure_ascii=False)))
    commits: set[str] = set()
    for repo in _repositories(base):
        if not tokens - commits:
            break
        p = subprocess.run(["git", "-C", str(repo), "cat-file", "--batch-check"], check=True, capture_output=True,
                           text=True, input="".join(f"{t}\n" for t in sorted(tokens - commits)))
        commits |= {line.split()[0] for line in p.stdout.splitlines() if line.split()[1:2] == ["commit"]}
    return commits


def normalise(trace: dict, base: Path, facts: str, task_ids: list[str], commits: set[str]) -> dict:
    """Normalise run-specific values in `trace`, keeping abbreviated SHA lengths as `<SHAn:k>`.

    Only the 40-hex tokens in `commits` (the run's commit SHAs) and the abbreviations that are the prefix of
    exactly one of them are replaced; every other hex token, such as a round's tree SHA, stays verbatim.
    """
    n = PARITY_NORMALISATION
    places: dict[str, str] = {}
    for path, placeholder in zip((str(base), facts, str(ROOT), tempfile.gettempdir()), n["paths"]):
        for variant in (path, str(Path(path).resolve())):
            places.setdefault(variant, placeholder)
    # a path is replaced only as a whole path: `/tmp` must not eat the start of the name `/tmpab12cd34`
    by_length = [(re.compile(re.escape(p) + r"(?![A-Za-z0-9_.-])"), ph)
                 for p, ph in sorted(places.items(), key=lambda kv: -len(kv[0]))]
    ids = {tid: n["task_id_placeholder"].format(i) for i, tid in enumerate(task_ids, 1)}
    ids_by_length = sorted(ids.items(), key=lambda kv: -len(kv[0]))
    shas: dict[str, int] = {}
    temp_re, sha_re, short_re = re.compile(n["temp_name"]), re.compile(n["sha"]), re.compile(n["short_sha"])
    extra = [(re.compile(p), r) for p, r in n["extra_patterns"]]
    abbreviate = False  # the first walk numbers the full SHAs; the second also maps their abbreviations

    def full_sha(m: re.Match) -> str:
        if m.group(0) not in commits:
            return m.group(0)
        idx = shas.setdefault(m.group(0), len(shas) + 1)
        return n["sha_placeholder"].format(idx)

    def short(m: re.Match) -> str:
        token = m.group(0)
        hits = [sha for sha in commits if sha.startswith(token)]
        if len(hits) != 1:
            return token
        return n["short_sha_placeholder"].format(shas.setdefault(hits[0], len(shas) + 1), len(token))

    def text(s: str) -> str:
        for path, placeholder in by_length:
            s = path.sub(lambda _: placeholder, s)
        s = temp_re.sub(lambda m: m.group(1) + n["temp_placeholder"], s)
        for tid, placeholder in ids_by_length:
            s = s.replace(tid, placeholder)
        s = sha_re.sub(full_sha, s)
        if abbreviate:
            s = short_re.sub(short, s)
        for pattern, replacement in extra:
            s = pattern.sub(replacement, s)
        return s

    def walk(v):
        if isinstance(v, str):
            return text(v)
        if isinstance(v, list):
            return [walk(x) for x in v]
        if isinstance(v, dict):
            return {text(k): (n["session_placeholder"] if k in n["session_keys"] and isinstance(v[k], str)
                              else walk(v[k])) for k in sorted(v)}
        return v

    trace = dict(trace)
    trace["tasks"] = [None if t is None else {k: v for k, v in t.items() if k not in n["task_json_keys_dropped"]}
                      for t in trace["tasks"]]
    replaced = n["event_payload_keys_replaced"]
    trace["events"] = [[tid, seq, type_, {k: n["pid_placeholder"] if k in replaced.get(type_, ()) else v
                                          for k, v in payload.items()} if isinstance(payload, dict) else payload]
                       for tid, seq, type_, payload in trace["events"]]
    for k in sorted(trace):
        walk(trace[k])
    abbreviate = True
    return {k: walk(trace[k]) for k in sorted(trace)}


def digest(trace: dict) -> str:
    return hashlib.sha256(json.dumps(trace, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def section_digests(trace: dict) -> dict[str, str]:
    return {s: hashlib.sha256(json.dumps(trace[s], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            for s in SECTIONS}


def first_difference(a, b, path: str = "trace"):
    if type(a) is not type(b):
        return path, a, b
    if isinstance(a, dict):
        for k in sorted(set(a) | set(b)):
            if k not in a or k not in b:
                return f"{path}.{k}", a.get(k, "<missing>"), b.get(k, "<missing>")
            d = first_difference(a[k], b[k], f"{path}.{k}")
            if d:
                return d
        return None
    if isinstance(a, list):
        for i, (x, y) in enumerate(zip(a, b)):
            d = first_difference(x, y, f"{path}[{i}]")
            if d:
                return d
        return None if len(a) == len(b) else (f"{path}.length", len(a), len(b))
    return None if a == b else (path, a, b)


def difference_message(name: str, diff: tuple) -> str:
    """Format the first differing path and both values (a 200-char window for strings)."""
    path, a, b = diff
    if isinstance(a, str) and isinstance(b, str):
        i = next((k for k, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
        lo = max(0, i - 100)
        a, b = f"...{a[lo:i + 100]}... (first difference at character {i})", f"...{b[lo:i + 100]}..."
    return f"{name} traced twice differs at {path}: {a!r} != {b!r}"


def trace_scenario(name: str) -> dict:
    """Run one BASELINE_SCENARIO_EVENTS scenario with logging wrappers and return its raw/normalised trace."""
    _ensure_paths()
    tg = _test_graph()
    from test_task import RepoFixture

    class _ScenarioRun(RepoFixture):
        _events = tg.EventSequenceParityTest._events

        def setUp(self):
            facts = tempfile.TemporaryDirectory()
            self.addCleanup(facts.cleanup)
            self.facts = facts.name
            patch_env = mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": facts.name})
            patch_env.start()
            self.addCleanup(patch_env.stop)
            super().setUp()
            self.base = Path(self.tmp.name)
            _swap_wrappers(self.base / "bin")
            self.cli: list = []
            patch_run = mock.patch.object(subprocess, "run", _recording_run(subprocess.run, self.cli))
            patch_run.start()
            self.addCleanup(patch_run.stop)
            self.facts_was_empty = not any(Path(facts.name).iterdir())

        def _scenario(self):
            pass

    run = _ScenarioRun("_scenario")
    try:
        run.setUp()
        getattr(tg.EventSequenceParityTest, f"test_{name}_event_sequence")(run)
        raw, ids = _collect(run.base, run.env, run.cli)
        commits = commit_shas(raw, run.base)
        return {
            "raw": raw,
            "trace": normalise(raw, run.base, run.facts, ids, commits),
            "commits": commits,
            "env": run.env,
            "facts": run.facts,
            "facts_was_empty": run.facts_was_empty,
            "cli_envs": [c["env"] for c in run.cli],
            "runs": None,
            "base": run.base,
            "task_ids": ids,
        }
    finally:
        try:
            run.tearDown()
        finally:
            run.doCleanups()


def trace_eval(case_file: Path) -> dict:
    """Run one checked-in eval case via evals.replay with logging wrappers and return its raw/normalised trace."""
    _ensure_paths()
    from agentkit import evals

    facts = tempfile.TemporaryDirectory()
    try:
        seen: dict = {}
        cli: list = []
        collected: dict = {}
        real_env = evals._env

        def env_spy(base, wrapper, extra):
            env = real_env(base, wrapper, extra)
            _swap_wrappers(Path(wrapper))
            seen.update(base=Path(base), env=env, facts_was_empty=not any(Path(facts.name).iterdir()))
            return env

        def on_tasks(_observed):
            raw, ids = _collect(seen["base"], seen["env"], cli)
            commits = commit_shas(raw, seen["base"])
            collected.update(raw=raw, trace=normalise(raw, seen["base"], facts.name, ids, commits), task_ids=ids,
                             commits=commits)

        with mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": facts.name}), \
                mock.patch.object(evals, "_env", env_spy), \
                mock.patch.object(subprocess, "run", _recording_run(subprocess.run, cli)):
            for key in CALLER_VARS:  # restored by patch.dict on exit
                os.environ.pop(key, None)
            outcome = evals.replay(case_file, on_tasks=on_tasks)
        if not outcome.ok:
            raise AssertionError(f"{case_file.stem}: {outcome.detail}")
        if "trace" not in collected:
            raise AssertionError(f"{case_file.stem}: replay ended before its trace was collected")
        return {
            "raw": collected["raw"],
            "trace": collected["trace"],
            "commits": collected["commits"],
            "env": seen["env"],
            "facts": facts.name,
            "facts_was_empty": seen["facts_was_empty"],
            "cli_envs": [c["env"] for c in cli],
            "runs": json.loads(case_file.read_text()).get("runs", 1),
            "base": seen["base"],
            "task_ids": collected["task_ids"],
        }
    finally:
        facts.cleanup()


def trace_all() -> tuple[dict[str, dict], dict[str, dict]]:
    """Trace every covered scenario and eval case twice; return (first_runs, second_runs)."""
    tg = _test_graph()
    scenarios = list(tg.BASELINE_SCENARIO_EVENTS)
    cases = covered_cases()
    first: dict[str, dict] = {}
    for name in scenarios:
        first[name] = trace_scenario(name)
    for case_file in cases:
        first[case_file.stem] = trace_eval(case_file)
    second: dict[str, dict] = {}
    for name in scenarios:
        second[name] = trace_scenario(name)
    for case_file in cases:
        second[case_file.stem] = trace_eval(case_file)
    return first, second


def digests() -> dict[str, dict]:
    """Trace every covered run twice, verify each pair matches, and return whole + per-section digests."""
    first, second = trace_all()
    diffs = []
    for name in sorted(first):
        diff = first_difference(first[name]["trace"], second[name]["trace"])
        if diff:
            diffs.append(difference_message(name, diff))
    if diffs:
        raise TraceMismatchError("\n".join(diffs))
    return {
        name: {"digest": digest(first[name]["trace"]), "sections": section_digests(first[name]["trace"])}
        for name in sorted(first)
    }


@contextmanager
def _standalone_env():
    """Apply the fixture environment from Makefile before importing agentkit or test modules."""
    keys = ("AGEHA_LANG", "AGEHA_SETTINGS_DIR", "AGEHA_MODELS_OVERLAY", "AGEHA_EVALS_DIR", "AGEHA_FACTS_DIR")
    saved = {k: os.environ.get(k) for k in keys}
    with tempfile.TemporaryDirectory() as facts_dir:
        os.environ["AGEHA_LANG"] = "en"
        os.environ["AGEHA_SETTINGS_DIR"] = "/nonexistent/ageha-test-settings"
        os.environ["AGEHA_MODELS_OVERLAY"] = "/nonexistent/ageha-test-overlay"
        os.environ.pop("AGEHA_EVALS_DIR", None)
        os.environ["AGEHA_FACTS_DIR"] = facts_dir
        try:
            yield facts_dir
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def main() -> int:
    with _standalone_env():
        try:
            result = digests()
        except TraceMismatchError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(json.dumps(result, sort_keys=True))
        return 0


if __name__ == "__main__":
    sys.exit(main())
