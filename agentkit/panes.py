"""The implementer as an interactive Claude Code session in a Rex pane, so the person can watch it think and work
live and type an instruction to it while it works (`ageha watch`, `i`).

The pipeline still drives it: the prompt is the session's first message, a Stop hook (in the session's own
--settings) writes Claude Code's stop record to a file when the agent finishes its turn, and the pipeline then
ends the session by its pid and reads the reply and token use from the record and the transcript. Anything the
person types while it works is part of that turn (Claude Code queues it until the agent can take it). The pane is
kept for reading; the next round opens a new one with --resume.

Permissions are the headless implementer's, with --permission-mode dontAsk: anything outside the allow list is
refused without asking, so nothing waits for an answer nobody will give. Claude Code asks whether a folder is
trusted the first time it opens it; a session is only started where the model's config already trusts the
worktree or a folder above it (`ageha setup` trusts the worktree roots). Otherwise, or without Rex, the
implementer runs headless as before (agentkit/runtimes.py); `unusable` says why.
"""

from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from . import tunables

ROOT = Path(__file__).resolve().parent.parent
EXEC = ROOT / "agentkit" / "pane_exec.py"
ARGV_LIMIT = 100_000  # one argv word may not exceed 128 KiB on Linux; a longer prompt runs headless
POLL_S = 0.5

OpenPane = Callable[[list[str], Path], "str | None"]  # (argv, cwd) -> the new pane's block id, None when it failed
PaneAlive = Callable[[str], bool]


@dataclass(frozen=True)
class Host:
    """Where panes are opened (agentkit/rexui.py gives one per task)."""
    open: OpenPane
    alive: PaneAlive


def state_file(config_dir: Path) -> Path:
    """Claude Code's global state file (trusted folders among it): inside a config dir given by CLAUDE_CONFIG_DIR,
    ~/.claude.json for the default ~/.claude."""
    if config_dir == Path.home() / ".claude" and not os.environ.get("CLAUDE_CONFIG_DIR"):
        return Path.home() / ".claude.json"
    return config_dir / ".claude.json"


def trusted(config_dir: Path, path: Path, inherit: bool = True) -> bool:
    """Whether Claude Code with `config_dir` trusts `path`: it, or (inherit) a folder above it, was accepted once.
    A repository is trusted only by its own entry: Claude Code asks for it even under a trusted folder."""
    try:
        projects = json.loads(state_file(config_dir).read_text()).get("projects") or {}
    except (OSError, ValueError):
        return False
    for p in (path, *path.parents) if inherit else (path,):
        if (projects.get(str(p)) or {}).get("hasTrustDialogAccepted"):
            return True
    return False


def trust(config_dir: Path, roots: list[Path]) -> list[Path]:
    """Mark `roots` as trusted in `config_dir`'s .claude.json; returns those that were not trusted before."""
    path = state_file(config_dir)
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        data = {}
    projects = data.setdefault("projects", {})
    added = [r for r in roots if not trusted(config_dir, r)]
    for r in added:
        projects.setdefault(str(r), {})["hasTrustDialogAccepted"] = True
    if added:
        tmp = path.with_suffix(".json.ageha-tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False))
        os.replace(tmp, path)
    return added


def unusable(config_dir: Path | None, cwd: Path, prompt: str) -> str | None:
    """Why the implementer cannot run in a pane here (None when it can)."""
    if config_dir is None:
        return "not a Claude Code model"
    if len(prompt.encode()) > ARGV_LIMIT:
        return "the prompt is too long for a command-line argument"
    if not trusted(config_dir, cwd.resolve()):
        return f"{config_dir} does not trust {cwd} (run `ageha setup`)"
    repo = repository(cwd)
    if repo is not None and not trusted(config_dir, repo, inherit=False):
        return (f"{config_dir} does not trust the repository {repo}: start that model's Claude Code in the "
                "repository once and answer Yes")
    return None


def repository(cwd: Path) -> Path | None:
    """The repository a worktree belongs to, as Claude Code names it when it asks for trust: the folder holding
    the common git directory (a worktree in a trusted place still asks when its repository is elsewhere)."""
    try:
        p = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return Path(p.stdout.strip()).resolve().parent if p.returncode == 0 and p.stdout.strip() else None


def project_dir(config_dir: Path, cwd: str) -> Path:
    """Claude Code keeps a project's transcripts under projects/<cwd with / and . replaced by ->."""
    return config_dir / "projects" / cwd.replace("/", "-").replace(".", "-")


def session_started(config_dir: Path, cwd: Path, since: float) -> Callable[[], bool]:
    """Whether a session in `cwd` has written its transcript since `since` (it does on its first message; one
    that has not is held by a dialog or failed)."""
    def started() -> bool:
        d = project_dir(config_dir, str(cwd))
        return d.is_dir() and any(f.stat().st_mtime >= since for f in d.glob("*.jsonl"))
    return started


def stop_hook(done: Path) -> dict:
    """Settings fragment: write Claude Code's stop record to `done` when the agent finishes its turn."""
    return {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": f"cat > {shlex.quote(str(done))}"}]}]}}


def _ts(value: object) -> float:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def usage(transcript: Path, since: float = 0.0) -> dict:
    """Token use of a session from `since` on (a resumed session's transcript holds the earlier rounds too), in
    the shape of a headless reply's usage. Claude Code writes one line per content block, each carrying its
    message's usage, so each message counts once."""
    seen: dict[str, dict] = {}
    try:
        lines = transcript.read_text(errors="replace").splitlines()
    except OSError:
        lines = []
    for line in lines:
        try:
            d = json.loads(line)
            m = d.get("message") or {}
        except (ValueError, AttributeError):
            continue
        if _ts(d.get("timestamp")) < since:
            continue
        if m.get("role") == "assistant" and isinstance(m.get("usage"), dict):
            seen[m.get("id") or str(len(seen))] = m["usage"]
    total = {k: sum(int(u.get(k) or 0) for u in seen.values())
             for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")}
    return {"usage": total, "num_turns": len(seen)}


def run(cmd: list[str], env: dict, cwd: Path, done: Path, host: Host, timeout_s: int,
        started: Callable[[], bool] = lambda: True) -> dict:
    """Start `cmd` (an interactive Claude Code whose settings include stop_hook(done)) in a new pane and wait
    for its stop record. Returns the record (session_id, transcript_path, last_assistant_message).

    Raises TimeoutError when it does not finish in time, RuntimeError when the pane cannot be opened or ends
    without a record (the person closed it, or Claude Code exited)."""
    done.unlink(missing_ok=True)
    work = done.parent
    spec, pidfile = work / f"{done.stem}.spawn.json", work / f"{done.stem}.pid"
    pidfile.unlink(missing_ok=True)
    fd = os.open(spec, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # the environment may carry credentials
    with os.fdopen(fd, "w") as f:
        json.dump({"cmd": cmd, "env": env, "cwd": str(cwd), "pidfile": str(pidfile)}, f)
    block = host.open([sys.executable, "-I", str(EXEC), str(spec)], cwd)
    if not block:
        spec.unlink(missing_ok=True)
        raise RuntimeError("Rex could not open the implementer's pane")
    start, missing = time.monotonic(), 0
    try:
        # graces: the transcript appears with the first message, before the model answers
        start_grace, session_grace = tunables.value("pane_start_grace_s"), tunables.value("pane_session_grace_s")
        gone_checks = tunables.value("pane_gone_checks")
        while (record := _record(done)) is None:
            if time.monotonic() - start > timeout_s:
                raise TimeoutError(f"the implementer did not finish within {timeout_s}s")
            missing = 0 if host.alive(block) else missing + 1
            if missing >= gone_checks:  # several in a row: one failed `rex` call is not a closed pane
                raise RuntimeError("the implementer's pane closed before the agent finished")
            pid = _pid(pidfile)
            if pid is None and time.monotonic() - start > start_grace:
                raise RuntimeError(f"Claude Code did not start in the implementer's pane within {start_grace}s")
            if not started() and time.monotonic() - start > session_grace:
                raise RuntimeError(f"the implementer's session did not start within {session_grace}s (Claude Code "
                                   "may be showing a dialog in the pane)")
            if pid is not None and not _running(pid) and _record(done) is None:
                raise RuntimeError("Claude Code exited in the implementer's pane before the agent finished")
            time.sleep(POLL_S)
        return record
    finally:
        spec.unlink(missing_ok=True)
        end(pidfile)


def _record(done: Path) -> dict | None:
    """The stop record, once the hook has written all of it."""
    try:
        d = json.loads(done.read_text())
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) else None


def _pid(pidfile: Path) -> int | None:
    try:
        return int(pidfile.read_text())
    except (OSError, ValueError):
        return None


def _running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def end(pidfile: Path) -> None:
    """End the session in the pane (its screen stays for reading)."""
    pid = _pid(pidfile)
    if pid is None:
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    pidfile.unlink(missing_ok=True)
