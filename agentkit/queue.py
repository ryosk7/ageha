"""A queue of specs that start by themselves when a running task ends (roadmap process/S10; D-0033, D-0044).

store.ROOT/queue.json holds the entries, changed only under an flock on store.ROOT/queue.lock and written
atomically; store.ROOT/queue/<id>.md is the spec as it was queued, <id>.log the launcher's output.

An entry is `queued`, then `starting` (a slot is reserved: `dispatcher`, `launcher`, the `cast` it was
admitted with), then `started` (its task record exists: `task`), or `failed` (`reason`, and `exit`, `log`
when known), or `dropped`. `fill` starts the oldest ready entries while fewer than the `max_running_tasks`
tunable run and every endpoint (modelfacts.scope) of the candidate cast has room (the limit admission has learned for
it, else its `concurrency` in models.json). Triggers: a task's report (task._report), a launcher's end, `ageha queue add` and
`ageha queue fill`. The lock is not reentrant: the functions that take it
are never called while it is held.
"""

from __future__ import annotations

import collections
import contextlib
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import admission, events, gitutil, modelfacts, registry, rexui, store, tunables
from . import spec as specmod
from .store import Status

ENTRY_ENV = "AGEHA_QUEUE_ENTRY"  # set for the `ageha run` of a queued entry: its id
# what a queue-started process must not inherit from the process that launched it
DROPPED_ENV = (rexui.REPORT, rexui.CALLER, rexui.DASH_BLOCK, rexui.DETACHED, "REX_BLOCK", ENTRY_ENV)

Entry = dict


class QueueError(Exception):
    pass


def _file() -> Path:
    return store.ROOT / "queue.json"


def _dir() -> Path:
    return store.ROOT / "queue"


@contextlib.contextmanager
def lock():
    """The queue lock: an exclusive flock on a fresh open of queue.lock (so not reentrant)."""
    store.ROOT.mkdir(parents=True, exist_ok=True)
    with open(store.ROOT / "queue.lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _load() -> dict:
    try:
        d = json.loads(_file().read_text())
    except FileNotFoundError:
        return {"seq": 0, "entries": []}
    return d


def _save(d: dict) -> None:
    f = _file()
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_name(f"{f.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(d, indent=2, ensure_ascii=False))
    os.replace(tmp, f)


def _find(d: dict, entry_id: str) -> Entry:
    for e in d["entries"]:
        if e["id"] == entry_id:
            return e
    raise QueueError(f"no such queue entry: {entry_id}")


def alive(pid: int | None) -> bool:
    """Running, and not a zombie: a process that has exited counts as gone before its parent reaps it."""
    if not store.pid_alive(pid):
        return False
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat[stat.rindex(")") + 2:][:1] not in ("Z", "X")


# ---------------------------------------------------------------- entries

def add(spec: Path, repo: Path, after=(), base: str | None = None) -> Entry:
    """Queue a spec (its text is copied now). QueueError for an invalid spec, a detached HEAD without `base`,
    or an `after` item that is neither a task id nor a queue id."""
    try:
        text = Path(spec).read_text()
        parsed = specmod.parse(text)
    except (OSError, UnicodeError, specmod.SpecError) as e:  # UnicodeError: not UTF-8 text
        raise QueueError(f"invalid spec: {e}") from e
    try:
        top = gitutil.toplevel(Path(repo))
    except gitutil.GitError as e:
        raise QueueError(f"not a git repository: {repo}") from e
    base = base or gitutil.current_branch(top)
    if not base:
        raise QueueError("the repository is on a detached HEAD; pass --base")
    after = list(after)
    with lock():
        d = _load()
        known = {e["id"] for e in d["entries"]}
        for i, item in enumerate(after):
            if item in known:
                continue
            try:
                after[i] = store.resolve(item)  # a short id or prefix is stored as the long id (D-0059)
            except KeyError:
                raise QueueError(f"--after {item}: no such task or queue entry") from None
        d["seq"] += 1
        entry_id = f"Q-{d['seq']}"
        _dir().mkdir(parents=True, exist_ok=True)
        (_dir() / f"{entry_id}.md").write_text(text)
        e = {"id": entry_id, "spec": str(Path(spec).resolve()), "title": parsed.title, "repo": str(top),
             "base": base, "after": after, "added": time.time(), "state": "queued"}
        d["entries"].append(e)
        _save(d)
    return dict(e)


def entries() -> list[Entry]:
    return _load()["entries"]


def drop(entry_id: str) -> None:
    with lock():
        d = _load()
        e = _find(d, entry_id)
        if e["state"] != "queued":
            raise QueueError(f"{entry_id} is {e['state']}; only a queued entry can be dropped")
        e["state"] = "dropped"
        _save(d)


def attach(entry_id: str, task_id: str) -> None:
    """The entry's task record exists: `starting` becomes `started`."""
    with lock():
        d = _load()
        e = _find(d, entry_id)
        if e["state"] != "starting":
            raise QueueError(f"{entry_id} is {e['state']}, not starting; task {task_id} is not attached")
        e["state"], e["task"] = "started", task_id
        _save(d)
        added = e["added"]
    events.append(task_id, "queued", queue=entry_id, added=added)
    events.append(task_id, "dequeued", queue=entry_id)


def reserved_cast(entry_id: str) -> dict:
    with lock():
        e = _find(_load(), entry_id)
        if e["state"] != "starting":
            raise QueueError(f"{entry_id} is {e['state']}: its reservation was released")
        return dict(e["cast"])


def fail(entry_id: str, reason: str) -> None:
    """A `starting` entry becomes `failed` (an entry in any other state is left as it is)."""
    with lock():
        d = _load()
        e = _find(d, entry_id)
        if e["state"] == "starting":
            e["state"], e["reason"] = "failed", reason
            _save(d)


# ---------------------------------------------------------------- admission

def _scopes(names, models: dict) -> set[str]:
    return {modelfacts.scope(models[n]) for n in names if n and n in models}


def _capacity(models: dict) -> dict[str, int]:
    """Tasks each scope may hold: the limit admission has learned for it (adaptive/S1), else the lowest configured
    `concurrency` of its models. Admission state that cannot be read leaves the configured caps."""
    cap: dict[str, int] = {}
    for m in models.values():
        s = modelfacts.scope(m)
        cap[s] = min(cap.get(s, m.concurrency), m.concurrency)
    try:
        learned = admission.status()
    except (OSError, ValueError, admission.Timeout):
        return cap
    for row in learned:
        if row["scope"] in cap:
            cap[row["scope"]] = row["limit"]
    return cap


def _live_running(tasks) -> list:
    return [t for t in tasks if t.status is Status.RUNNING and alive(t.pid)]


def _held(d: dict, tasks, models: dict, candidate, skip_task: str | None = None) -> collections.Counter:
    """How many tasks and entries hold each scope. A running live task holds its team's scopes (the candidate
    cast's when its team is still empty: `candidate(t)`), a `starting` entry its recorded cast's."""
    held: collections.Counter = collections.Counter()
    for t in _live_running(tasks):
        if t.id == skip_task:
            continue
        names = [n for n in t.team.values() if n] or candidate(t)
        held.update(_scopes(names, models))
    for e in d["entries"]:
        if e["state"] == "starting":
            held.update(_scopes(e["cast"].values(), models))
    return held


def _repo_path(value) -> Path | None:
    return Path(value) if isinstance(value, (str, os.PathLike)) and value else None


def busy_models(task_id: str) -> set[str]:
    """The models whose scope is held as many times as its capacity by tasks and entries other than `task_id`.
    Called inside lock(); does not take it."""
    from . import task as taskmod
    models = registry.load()

    def candidate(t) -> list[str]:
        try:
            return list(_names(taskmod._available_cast(repo=_repo_path(t.repo))).values())
        except SystemExit:
            return []

    held = _held(_load(), store.all_tasks(), models, candidate, skip_task=task_id)
    cap = _capacity(models)
    return {n for n, m in models.items() if held[modelfacts.scope(m)] >= cap[modelfacts.scope(m)]}


def _names(cast) -> dict:
    from . import task as taskmod
    return {f: (getattr(cast, f).name if getattr(cast, f) else None) for f in taskmod.ROLE_FIELDS}


def _merged(item: str, d: dict, tasks: dict) -> bool:
    e = next((e for e in d["entries"] if e["id"] == item), None)
    if e is not None:
        if e["state"] != "started":
            return False
        item = e["task"]
    t = tasks.get(item)
    return t is not None and t.status is Status.MERGED


def _reconcile(d: dict) -> bool:
    """A `starting` entry whose launcher (or, before its pid is recorded, its dispatcher) is gone becomes
    `failed`; a dead launcher's process group is killed first, so an unattached `ageha run` it left is gone."""
    changed = False
    for e in d["entries"]:
        if e["state"] != "starting":
            continue
        if e.get("launcher") is not None:
            if alive(e["launcher"]):
                continue
            try:
                os.killpg(e["launcher"], signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        elif alive(e.get("dispatcher")):
            continue
        e["state"], e["reason"] = "failed", "launcher_gone"
        changed = True
    return changed


def _reserve(now: float | None) -> Entry | None:
    """One holding of the lock: reconcile, count, pick the candidate, admit it per endpoint and mark it
    `starting`. Returns the reserved entry, or None when nothing more fits now."""
    from . import task as taskmod
    with lock():
        d = _load()
        changed = _reconcile(d)
        try:
            all_tasks = store.all_tasks()
            running = len(_live_running(all_tasks)) + sum(e["state"] == "starting" for e in d["entries"])
            if running >= tunables.value("max_running_tasks"):
                return None
            by_id = {t.id: t for t in all_tasks}
            cand = next((e for e in d["entries"] if e["state"] == "queued"
                         and all(_merged(a, d, by_id) for a in e["after"])), None)
            if cand is None:
                return None
            cand_repo = _repo_path(cand.get("repo"))
            try:
                cast = taskmod._available_cast(repo=cand_repo)
            except SystemExit as e:  # fit.NoModel, or an unreadable role pin
                print(f"ageha queue: nothing starts: {e}", file=sys.stderr)
                return None
            names = _names(cast)
            models = registry.load()

            def candidate(t) -> list[str]:
                if t.repo == cand.get("repo"):
                    return list(names.values())
                try:
                    return list(_names(taskmod._available_cast(repo=_repo_path(t.repo))).values())
                except SystemExit:
                    return []

            held = _held(d, all_tasks, models, candidate)
            cap = _capacity(models)
            if any(held[s] >= cap.get(s, 0) for s in _scopes(names.values(), models)):
                return None
            cand.update(state="starting", dispatcher=os.getpid(), launcher=None, cast=names,
                        reserved=now or time.time())
            changed = True
            return dict(cand)
        finally:
            if changed:
                _save(d)


def _env(entry_id: str | None) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in DROPPED_ENV}
    env["AGENT_TO_AGENT"] = "1"
    # the same queue and tasks, whatever started this process; absolute, as the launcher runs in the repository
    env["AGENTKIT_STATE_DIR"] = os.path.abspath(store.ROOT)
    if entry_id:
        env[ENTRY_ENV] = entry_id
    return env


def fill(now: float | None = None) -> list[str]:
    """Start queued entries while there is room; returns the queue ids launched. Writes nothing to stdout."""
    if not _file().exists():
        return []
    launched = []
    while True:
        e = _reserve(now)
        if e is None:
            return launched
        log = _dir() / f"{e['id']}.log"
        try:
            log.parent.mkdir(parents=True, exist_ok=True)
            with open(log, "ab") as out:
                p = subprocess.Popen([rexui.AGEHA, "queue", "launch", e["id"]], cwd=e["repo"], env=_env(e["id"]),
                                     stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                     start_new_session=True)
        except (OSError, ValueError, subprocess.SubprocessError) as err:
            with lock():
                d = _load()
                cur = _find(d, e["id"])
                if cur["state"] == "starting":
                    cur["state"], cur["reason"] = "failed", f"{type(err).__name__}: {err}"
                    _save(d)
            continue
        with lock():
            d = _load()
            cur = _find(d, e["id"])
            if cur["state"] == "starting" and cur.get("launcher") is None:
                cur["launcher"] = p.pid
                _save(d)
        launched.append(e["id"])


# ---------------------------------------------------------------- launcher

def run_command(entry: Entry) -> list[str]:
    return [rexui.AGEHA, "run", str(_dir() / f"{entry['id']}.md"), "-C", entry["repo"], "--base", entry["base"]]


def launch(entry_id: str) -> int:
    """The launcher (`ageha queue launch ID`): claim the entry while it is still `starting`, run its task as a
    child outside the lock, record how a launch without a task ended, then fill."""
    me = os.getpid()
    with lock():
        d = _load()
        try:
            e = _find(d, entry_id)
        except QueueError:
            return 0
        if e["state"] != "starting" or e.get("launcher") not in (None, me):
            return 0  # the reservation was released: nothing runs
        e["launcher"] = me
        _save(d)
        entry = dict(e)
    log = _dir() / f"{entry_id}.log"
    with open(log, "ab") as out:
        rc = subprocess.run(run_command(entry), cwd=entry["repo"], env=_env(entry_id), stdin=subprocess.DEVNULL,
                            stdout=out, stderr=subprocess.STDOUT).returncode
    with lock():
        d = _load()
        e = _find(d, entry_id)
        if e["state"] == "starting":
            e.update(state="failed", reason="launch_failed", exit=rc, log=str(log))
            _save(d)
        elif e["state"] == "failed" and "exit" not in e:
            e.update(exit=rc, log=str(log))
            _save(d)
    try:
        fill()
    except Exception as err:  # the launch is recorded; a failed refill waits for the next trigger
        print(f"ageha queue: fill failed: {err}", file=sys.stderr)
    return 0

