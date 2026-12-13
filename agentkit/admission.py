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


def _append_audit(path: Path, scope: str, old: int, new: int, reason: str) -> None:
    rec = {"time": _now_wall(), "scope": scope, "old": old, "new": new, "reason": reason}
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
                        _append_audit(audit_path, scope, old, limit, "max_lowered")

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
    try:
        state = _read_state(state_path, scope)
        if state is None:
            return None
        _, limit, successes = state
        max_limit = int(tunables.value("admission_max"))
        decrease = float(tunables.value("admission_decrease"))
        growth_successes = int(tunables.value("admission_growth_successes"))

        if limit > max_limit:
            old, limit = limit, max_limit
            _write_state(state_path, scope, limit, successes)
            _append_audit(audit_path, scope, old, limit, "max_lowered")

        if overflowed_under_load:
            old = limit
            limit = min(max(1, math.floor(limit * decrease)), max_limit)
            successes = 0
            _write_state(state_path, scope, limit, successes)
            if limit != old:
                _append_audit(audit_path, scope, old, limit, "overflow_under_load")
        elif ok:
            successes += 1
            if limit < max_limit and successes >= growth_successes * limit:
                old, limit, successes = limit, min(limit + 1, max_limit), 0
                _write_state(state_path, scope, limit, successes)
                if limit != old:
                    _append_audit(audit_path, scope, old, limit, "growth")
            else:
                _write_state(state_path, scope, limit, successes)

        return limit
    finally:
        _unlock_and_close(lock_f)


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
