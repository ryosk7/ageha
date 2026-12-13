"""Adaptive per-scope admission control shared across ageha processes (roadmap models/S3).

Each scope has a state file, a lock file, an audit JSONL file and one hold file per live slot holder under
`modelfacts.root() / "admission"`. Holders keep a shared `flock` on their hold file; a dead holder's lock is
released by the kernel and the next caller removes its file. Limits drop on overflow under load and grow back
after enough ok reports, bounded by the `admission_*` tunables read fresh on every operation.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import math
import os
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import IO

from agentkit import modelfacts, tunables


class Timeout(Exception):
    """Raised when a slot or state lock cannot be obtained within the deadline."""


@dataclass(frozen=True)
class Grant:
    """What `slot` yields when granted: other live holders at grant time, the scope's limit then, and the
    descriptor of this holder's hold file (the one carrying the shared `flock` a child may inherit)."""
    others: int
    limit: int
    hold_fd: int = field(default=-1, compare=False)


_FDS_LOCK = threading.Lock()
_OPEN_FILES: set[IO[bytes]] = set()


def _after_fork_child() -> None:
    # Close every inherited admission descriptor without calling flock(LOCK_UN) so the parent's lock stays
    # intact while alive and releases immediately when the parent dies.
    files = list(_OPEN_FILES)
    _OPEN_FILES.clear()
    _FDS_LOCK.release()
    for f in files:
        try:
            f.close()
        except OSError:
            pass


os.register_at_fork(before=_FDS_LOCK.acquire, after_in_parent=_FDS_LOCK.release, after_in_child=_after_fork_child)


def _open_tracked(path: Path, mode: str) -> IO[bytes]:
    with _FDS_LOCK:
        f: IO[bytes] = open(path, mode)  # noqa: SIM115
        _OPEN_FILES.add(f)
        return f


def _close_tracked(f: IO[bytes]) -> None:
    with _FDS_LOCK:
        _OPEN_FILES.discard(f)
        f.close()


def _unlock_and_close(f: IO[bytes]) -> None:
    try:
        fcntl.flock(f, fcntl.LOCK_UN)
    except OSError:
        pass
    _close_tracked(f)


def _dir() -> Path:
    return modelfacts.root() / "admission"


def _digest(scope: str) -> str:
    return hashlib.sha256(scope.encode("utf-8", "surrogateescape")).hexdigest()[:32]


def _now_wall() -> float:
    fn = getattr(time, "time", None)
    return float(fn()) if callable(fn) else datetime.now(timezone.utc).timestamp()


def _timeout_error(scope: str, limit: int | None, holders: int | None) -> Timeout:
    if limit is None or holders is None:
        return Timeout(f"admission timeout for {scope}: state lock busy (limit=unknown, holders=unknown)")
    return Timeout(f"admission timeout for {scope}: limit={limit}, holders={holders}")


def _read_state(path: Path, expected_scope: str | None = None) -> tuple[str, int, int] | None:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(d, dict):
        return None
    sc, limit, successes = d.get("scope"), d.get("limit"), d.get("successes")
    if not isinstance(sc, str) or (expected_scope is not None and sc != expected_scope):
        return None
    if type(limit) is not int or limit < 1 or type(successes) is not int or successes < 0:
        return None
    return sc, limit, successes


def _write_state(path: Path, scope: str, limit: int, successes: int) -> None:
    payload = json.dumps({"scope": scope, "limit": limit, "successes": successes}, ensure_ascii=True)
    tmp = path.parent / f"{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def _append_audit(
    path: Path, scope: str, old: int, new: int, reason: str, successes: int, growth_successes: int, decrease: float
) -> None:
    rec = {"time": _now_wall(), "scope": scope, "old": old, "new": new, "reason": reason, "successes": successes,
           "growth_successes": growth_successes, "decrease": decrease}
    line = (json.dumps(rec, ensure_ascii=True) + "\n").encode("ascii")
    with path.open("ab+") as f:
        size = f.seek(0, os.SEEK_END)
        if size > 0:
            f.seek(size - 1)
            if f.read(1) != b"\n":
                f.write(b"\n")
        f.write(line)
        f.flush()


def _last_audit(path: Path) -> dict | None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in reversed(text.split("\n")):
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(obj, dict):
            return obj
    return None


def _count_holders(d: Path, digest: str, *, cleanup: bool) -> int:
    live = 0
    for hold_path in list(d.glob(f"{digest}.hold.*")):
        try:
            f = _open_tracked(hold_path, "rb")
        except OSError:
            continue
        acquired = False
        try:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except BlockingIOError:
                live += 1
            if acquired and cleanup:
                with contextlib.suppress(FileNotFoundError):
                    hold_path.unlink()
        finally:
            if acquired:
                _unlock_and_close(f)
            else:
                _close_tracked(f)
    return live


def _create_hold(d: Path, digest: str) -> tuple[Path, IO[bytes]]:
    hold_path = d / f"{digest}.hold.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex}"
    hold_f = _open_tracked(hold_path, "xb")
    try:
        fcntl.flock(hold_f, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BaseException:
        _release(hold_path, hold_f)
        raise
    return hold_path, hold_f


def _release(hold_path: Path, hold_f: IO[bytes]) -> None:
    with contextlib.suppress(FileNotFoundError):
        hold_path.unlink()
    with contextlib.suppress(OSError):
        _unlock_and_close(hold_f)


def _release_hold(scope: str, hold_path: Path, hold_f: IO[bytes]) -> None:
    # Close the descriptor without flock(LOCK_UN): the shared lock belongs to the open file description, and
    # LOCK_UN would drop it for a child that inherited the descriptor too. The kernel releases the lock only
    # when the last descriptor to that description closes; until then the hold file keeps its slot counted.
    _close_tracked(hold_f)
    lock_path = _dir() / f"{_digest(scope)}.lock"
    try:
        lock_f = _acquire_state_lock(scope, lock_path, "ab", modelfacts.FACTS_LOCK_WAIT_S)
    except Timeout:
        # The probe is skipped; the now-unlocked hold file is removed by the next caller's
        # _count_holders(cleanup=True) scan.
        return
    assert lock_f is not None
    try:
        # Every holder scan runs under the state lock, so a probe inside the same lock can never be seen as
        # a live holder. The probe is always closed (releasing its exclusive lock) before the state lock is
        # released, even when the flock or the unlink fails; a failed unlink propagates.
        probe: IO[bytes] | None = None
        try:
            try:
                probe = _open_tracked(hold_path, "rb")
            except FileNotFoundError:
                return
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                # A child still holds the shared lock: the entry stays, and the next caller drops it once the
                # hold file can be locked exclusively.
                return
            with contextlib.suppress(FileNotFoundError):
                hold_path.unlink()
        finally:
            if probe is not None:
                _close_tracked(probe)
    finally:
        _unlock_and_close(lock_f)


def _acquire_state_lock(
    scope: str, lock_path: Path, mode: str, wait_s: float, *, missing_ok: bool = False
) -> IO[bytes] | None:
    deadline = time.monotonic() + wait_s
    attempt = 0
    while True:
        if attempt > 0 and time.monotonic() >= deadline:
            raise Timeout(f"admission timeout for {scope}: state lock busy")
        try:
            f = _open_tracked(lock_path, mode)
        except FileNotFoundError:
            if missing_ok:
                return None
            raise
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return f
        except BlockingIOError:
            _close_tracked(f)
        except BaseException:
            _close_tracked(f)
            raise
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Timeout(f"admission timeout for {scope}: state lock busy")
        time.sleep(min(modelfacts.FACTS_LOCK_RETRY_S, remaining))
        attempt += 1


def _acquire_slot(scope: str, start_limit: int, timeout_s: float) -> tuple[Grant, Path, IO[bytes], int]:
    # The deadline starts at entry: directory and path setup count against it.
    deadline = time.monotonic() + timeout_s
    d = _dir()
    d.mkdir(parents=True, exist_ok=True)
    digest = _digest(scope)
    state_path, lock_path, audit_path = d / f"{digest}.json", d / f"{digest}.lock", d / f"{digest}.jsonl"

    last_limit: int | None = None
    last_holders: int | None = None
    attempt = 0

    while True:
        if attempt > 0 and time.monotonic() >= deadline:
            raise _timeout_error(scope, last_limit, last_holders)

        lock_f = _open_tracked(lock_path, "ab")
        locked = False
        try:
            # Opening the lock file can take time (filesystem, the descriptor mutex, preemption): check the
            # deadline again right before trying the state lock, so a later attempt never tries it late.
            if attempt > 0 and time.monotonic() >= deadline:
                raise _timeout_error(scope, last_limit, last_holders)
            try:
                fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except BlockingIOError:
                pass

            if locked:
                max_limit = int(tunables.value("admission_max"))
                state = _read_state(state_path, scope)
                if state is None:
                    limit, successes, state_is_new = min(max(1, start_limit), max_limit), 0, True
                else:
                    _, limit, successes = state
                    state_is_new = False
                    if limit > max_limit:
                        old, limit = limit, max_limit
                        _write_state(state_path, scope, limit, successes)
                        _append_audit(audit_path, scope, old, limit, "max_lowered", successes,
                                      int(tunables.value("admission_growth_successes")),
                                      float(tunables.value("admission_decrease")))

                holders = _count_holders(d, digest, cleanup=True)
                last_limit, last_holders = limit, holders

                if holders < limit:
                    if attempt > 0 and time.monotonic() >= deadline:
                        raise _timeout_error(scope, limit, holders)
                    hold_path, hold_f = _create_hold(d, digest)
                    try:
                        if state_is_new:
                            _write_state(state_path, scope, limit, successes)
                    except BaseException:
                        _release(hold_path, hold_f)
                        raise
                    return Grant(others=holders, limit=limit, hold_fd=hold_f.fileno()), hold_path, hold_f, os.getpid()
        finally:
            if locked:
                _unlock_and_close(lock_f)
            else:
                _close_tracked(lock_f)

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _timeout_error(scope, last_limit, last_holders)
        time.sleep(min(modelfacts.FACTS_LOCK_RETRY_S, remaining))
        attempt += 1


@contextlib.contextmanager
def slot(scope: str, start_limit: int, timeout_s: float) -> Iterator[Grant]:
    """Wait for a slot in `scope` up to `timeout_s`, yielding Grant(others, limit, hold_fd) until block exit.

    On exit the taker's own hold descriptor is closed and the hold file is removed only if no child that
    inherited it (through `child_kwargs`) still holds it; otherwise it stays until the last such holder ends.
    """
    grant, hold_path, hold_f, owner_pid = _acquire_slot(scope, start_limit, timeout_s)
    try:
        yield grant
    finally:
        if os.getpid() == owner_pid:
            _release_hold(scope, hold_path, hold_f)


def child_kwargs(grant: Grant) -> dict:
    """`subprocess` keyword arguments that keep `grant`'s slot live inside the child.

    The supported launch is `subprocess.Popen`/`run` without `preexec_fn` (`start_new_session=True` is fine),
    started while the `slot` block is still open: the child inherits the hold descriptor, and the slot stays
    counted until the child (and any process it passed the descriptor on to) ends.
    """
    return {"pass_fds": (grant.hold_fd,)}


def report(scope: str, overflowed_under_load: bool, ok: bool) -> int | None:
    """Adapt the scope's limit from a call outcome. Returns the new limit, or None if the scope has no state."""
    d = _dir()
    digest = _digest(scope)
    state_path = d / f"{digest}.json"
    if not state_path.is_file():
        return None
    lock_path, audit_path = d / f"{digest}.lock", d / f"{digest}.jsonl"

    lock_f = _acquire_state_lock(scope, lock_path, "ab", modelfacts.FACTS_LOCK_WAIT_S)
    assert lock_f is not None
    changed = False  # a growth or overflow_under_load row was appended: the learner has something new
    try:
        state = _read_state(state_path, scope)
        if state is None:
            return None
        _, limit, successes = state
        max_limit = int(tunables.value("admission_max"))
        decrease = float(tunables.value("admission_decrease"))
        growth_successes = int(tunables.value("admission_growth_successes"))

        def audit(old: int, new: int, reason: str, count: int) -> None:
            _append_audit(audit_path, scope, old, new, reason, count, growth_successes, decrease)

        if limit > max_limit:
            old, limit = limit, max_limit
            _write_state(state_path, scope, limit, successes)
            audit(old, limit, "max_lowered", successes)

        if overflowed_under_load:
            old, counted = limit, successes
            limit = min(max(1, math.floor(limit * decrease)), max_limit)
            successes = 0
            _write_state(state_path, scope, limit, successes)
            if limit != old:
                audit(old, limit, "overflow_under_load", counted)
                changed = True
        elif ok:
            successes += 1
            if limit < max_limit and successes >= growth_successes * limit:
                old, counted = limit, successes
                limit, successes = min(limit + 1, max_limit), 0
                _write_state(state_path, scope, limit, successes)
                if limit != old:
                    audit(old, limit, "growth", counted)
                    changed = True
            else:
                _write_state(state_path, scope, limit, successes)
    finally:
        _unlock_and_close(lock_f)
    if changed:
        tune()
    return limit


# The learner's step sizes (not tunables): how far one round of evidence moves `admission_decrease` down (the drop
# was too small) or up (the drop was too large), and how many times `admission_growth_successes` ok reports after a
# growth count as stable.
DECREASE_TOO_SMALL_STEP = 0.8
DECREASE_TOO_LARGE_STEP = 1.1
STABLE_GROWTH_FACTOR = 2


def _audit_rows(text: str) -> list[dict]:
    rows = []
    for line in text.split("\n"):
        try:
            obj = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if (isinstance(obj, dict) and isinstance(obj.get("reason"), str) and isinstance(obj.get("scope"), str)
                and _number(obj.get("time")) and type(obj.get("old")) is int and type(obj.get("new")) is int):
            rows.append(obj)
    return rows


def _number(v: object) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _observations(rows: list[dict]) -> dict[str, list[tuple[str, float]]]:
    """(direction, closing row's time) per tunable from one scope's audit rows in file order. Directions are
    "down" and "up": the way the evidence says the tunable should move."""
    obs: dict[str, list[tuple[str, float]]] = {"admission_decrease": [], "admission_growth_successes": []}
    for i, row in enumerate(rows):
        if row["reason"] == "overflow_under_load":
            start = row["old"]
            for j in range(i + 1, len(rows)):
                nxt = rows[j]
                if nxt["reason"] == "overflow_under_load" and j == i + 1:
                    obs["admission_decrease"].append(("down", nxt["time"]))
                elif nxt["reason"] == "growth":
                    if nxt["new"] < start:
                        continue
                    obs["admission_decrease"].append(("up", nxt["time"]))
                break
        elif row["reason"] == "growth" and i + 1 < len(rows):
            nxt = rows[i + 1]
            wanted, seen = row.get("growth_successes"), nxt.get("successes")
            if type(wanted) is not int or type(seen) is not int:
                continue
            if nxt["reason"] == "overflow_under_load" and seen < wanted:
                obs["admission_growth_successes"].append(("up", nxt["time"]))
            elif seen >= STABLE_GROWTH_FACTOR * wanted:
                obs["admission_growth_successes"].append(("down", nxt["time"]))
    return obs


def _watermark(name: str) -> float:
    entries = tunables.audit(name)
    at = entries[-1].get("at") if entries else None
    return float(at) if _number(at) else -math.inf


def _clamped(name: str, v: float) -> float:
    t = tunables.REGISTRY[name]
    v = min(max(v, t.rail[0]), t.rail[1])
    return float(round(v)) if t.integer else v


def tune() -> None:
    """Learn `admission_decrease` and `admission_growth_successes` from every scope's audit (D-0044).

    Each observation is consumed by exactly one `tunables.learn` call: only rows closing at or after the tunable's
    last learned change and before this scan's start count, and every learn is stamped with that start. Learns
    nothing when its lock or a scope's state lock stays busy, or a scope's audit cannot be read.
    """
    d = _dir()
    if not d.is_dir():
        return
    try:
        tune_f = _acquire_state_lock("tune", d / "tune.lock", "ab", modelfacts.FACTS_LOCK_WAIT_S)
    except Timeout:
        return
    assert tune_f is not None
    try:
        t0 = _now_wall()
        found: dict[str, list[tuple[str, float]]] = {"admission_decrease": [], "admission_growth_successes": []}
        for audit_path in sorted(d.glob("*.jsonl")):
            stem = audit_path.stem
            try:
                lock_f = _acquire_state_lock(stem, d / f"{stem}.lock", "ab", modelfacts.FACTS_LOCK_WAIT_S)
            except Timeout:
                return
            assert lock_f is not None
            try:
                text = audit_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                # An unread scope would leave its observations out of the counts while the learn moves the
                # watermark past them: learn nothing, so no evidence is lost (as on a lock timeout).
                return
            finally:
                _unlock_and_close(lock_f)
            by_scope: dict[str, list[dict]] = {}
            for row in _audit_rows(text):
                by_scope.setdefault(row["scope"], []).append(row)
            for rows in by_scope.values():
                for name, obs in _observations(rows).items():
                    found[name].extend(obs)

        for name, obs in found.items():
            mark = _watermark(name)
            # Half-open [watermark, T0): a row stamped T0 may be appended after its scope was read, so it waits
            # for the next scan, whose lower bound is this T0.
            counted = [direction for direction, closed in obs if mark <= closed < t0]
            down, up = counted.count("down"), counted.count("up")
            if down == up:
                continue
            current = tunables.value(name)
            if name == "admission_decrease":
                proposal = current * (DECREASE_TOO_SMALL_STEP if down > up else DECREASE_TOO_LARGE_STEP)
                evidence = (f"admission audit: {down} drops followed straight by another overflow (drop too small) "
                            f"vs {up} drops grown back to the limit before them (drop too large)")
            else:
                proposal = current + (-1 if down > up else 1)
                evidence = (f"admission audit: {up} growths followed by an overflow within the growth window "
                            f"(grew too early) vs {down} growths that stayed stable for "
                            f"{STABLE_GROWTH_FACTOR}x the window (grew too late)")
            samples = max(down, up)
            if samples < tunables.REGISTRY[name].min_samples or _clamped(name, proposal) == current:
                continue
            tunables.learn(name, _clamped(name, proposal), evidence, samples, now=t0)
    finally:
        _unlock_and_close(tune_f)


def holders(scope: str) -> int:
    """Live holders of `scope` now (a caller inside its own `slot` block counts itself); 0 without state."""
    d = _dir()
    digest = _digest(scope)
    lock_f = _acquire_state_lock(scope, d / f"{digest}.lock", "rb", modelfacts.FACTS_LOCK_WAIT_S, missing_ok=True)
    if lock_f is None:  # no admission dir or no lock file for the scope
        return 0
    try:
        return _count_holders(d, digest, cleanup=False)
    finally:
        _unlock_and_close(lock_f)


def status() -> list[dict]:
    """Per scope with state: scope, effective limit (<= admission_max), live holders, and last_change."""
    d = _dir()
    if not d.is_dir():
        return []
    out: list[dict] = []
    for state_path in sorted(d.glob("*.json")):
        if not state_path.is_file():
            continue
        stem = state_path.stem
        lock_f = _acquire_state_lock(stem, d / f"{stem}.lock", "rb", modelfacts.FACTS_LOCK_WAIT_S, missing_ok=True)
        try:
            state = _read_state(state_path)
            if state is None:
                continue
            scope, limit, _ = state
            if _digest(scope) != stem:
                continue
            max_limit = int(tunables.value("admission_max"))
            holders = _count_holders(d, stem, cleanup=False)
            out.append({
                "scope": scope,
                "limit": min(limit, max_limit),
                "holders": holders,
                "last_change": _last_audit(d / f"{stem}.jsonl"),
            })
        finally:
            if lock_f is not None:
                _unlock_and_close(lock_f)
    out.sort(key=lambda r: r["scope"])
    return out
