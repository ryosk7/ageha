#!/usr/bin/env python3
"""Claude Code hook: a project's own verification must pass before an agent stops.

Wired as both a SessionStart hook and a Stop hook (same script; it dispatches on
hook_event_name). Contract:

* Verification entrypoint, first match wins, looked up at the git root:
    1. a `verify` target in Makefile / makefile / GNUmakefile  -> `make verify`
    2. a `verify` script in package.json                       -> `npm run --silent verify`
  A repo without either is not gated (nothing to run).
* SessionStart records the working-tree snapshot (a git tree id that includes
  uncommitted and untracked, non-ignored files) for the repo of the start cwd.
* Stop runs the entrypoint only when the snapshot differs from that baseline
  (or from HEAD if no baseline was recorded) and the same snapshot has not
  already passed. A pass is cached per snapshot, so an unchanged tree is never
  re-verified.
* On failure, Stop blocks with the output tail so the agent fixes it. After
  MAX_BLOCKS consecutive blocks in one session it lets the agent stop, with a
  warning that the change is unverified, so a failure the agent cannot fix
  never loops forever.

The hook never fails open silently on its own errors: internal errors are
reported as a warning (systemMessage) rather than swallowed.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

MAX_BLOCKS = 3
VERIFY_TIMEOUT_S = int(os.environ.get("AGENT_VERIFY_TIMEOUT", "540"))
TAIL_LINES = 80
STATE_DIR = Path(os.environ.get("AGENT_VERIFY_STATE_DIR")
                 or Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "agent-verify")

MAKEFILES = ("GNUmakefile", "makefile", "Makefile")
MAKE_VERIFY_RE = re.compile(r"^verify\s*:(?!=)", re.MULTILINE)


@dataclass(frozen=True)
class Entrypoint:
    argv: tuple[str, ...]
    label: str


def git(root: Path, *args: str, env: dict | None = None) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True,
                          text=True, env=env).stdout.strip()


def git_root(cwd: Path) -> Path | None:
    try:
        return Path(git(cwd, "rev-parse", "--show-toplevel"))
    except (subprocess.CalledProcessError, FileNotFoundError, NotADirectoryError):
        return None


def head_tree(root: Path) -> str | None:
    try:
        return git(root, "rev-parse", "HEAD^{tree}")
    except subprocess.CalledProcessError:
        return None  # no commits yet


def worktree_tree(root: Path) -> str:
    """Tree id of the working tree as `git add -A` would see it, without touching the real index."""
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index")}
        if head_tree(root):
            git(root, "read-tree", "HEAD", env=env)
        git(root, "add", "-A", env=env)
        return git(root, "write-tree", env=env)


def find_entrypoint(root: Path) -> Entrypoint | None:
    for name in MAKEFILES:
        mk = root / name
        if mk.is_file() and MAKE_VERIFY_RE.search(mk.read_text(errors="replace")):
            return Entrypoint(("make", "verify"), "make verify")
    pkg = root / "package.json"
    if pkg.is_file():
        try:
            scripts = json.loads(pkg.read_text()).get("scripts") or {}
        except (json.JSONDecodeError, AttributeError):
            scripts = {}
        if isinstance(scripts, dict) and "verify" in scripts:
            return Entrypoint(("npm", "run", "--silent", "verify"), "npm run verify")
    return None


def key(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()[:32]


def state_file(kind: str, *parts: str) -> Path:
    return STATE_DIR / kind / key(*parts)


def read_int(p: Path) -> int:
    try:
        return int(p.read_text().strip() or 0)
    except (FileNotFoundError, ValueError):
        return 0


def write(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


def emit(obj: dict) -> int:
    print(json.dumps(obj, ensure_ascii=False))
    return 0


def on_session_start(payload: dict, root: Path) -> int:
    write(state_file("baseline", payload.get("session_id", ""), str(root)), worktree_tree(root))
    return 0


def on_stop(payload: dict, root: Path) -> int:
    session = payload.get("session_id", "")
    entry = find_entrypoint(root)
    if entry is None:
        return 0

    tree = worktree_tree(root)
    baseline_file = state_file("baseline", session, str(root))
    baseline = baseline_file.read_text().strip() if baseline_file.exists() else head_tree(root)
    if tree == baseline:
        return 0  # nothing changed in this session
    passed = state_file("passed", str(root), tree)
    if passed.exists():
        return 0

    blocks_file = state_file("blocks", session, str(root))
    try:
        proc = subprocess.run(entry.argv, cwd=root, capture_output=True, text=True,
                              timeout=VERIFY_TIMEOUT_S, stdin=subprocess.DEVNULL)
        ok, output = proc.returncode == 0, proc.stdout + proc.stderr
        status = f"exit code {proc.returncode}"
    except subprocess.TimeoutExpired as e:
        ok, status = False, f"timed out after {VERIFY_TIMEOUT_S}s"
        output = (e.stdout or b"").decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
    except FileNotFoundError as e:
        ok, status, output = False, f"could not start: {e}", ""

    if ok:
        write(passed, "")
        blocks_file.unlink(missing_ok=True)
        return 0

    tail = "\n".join(output.rstrip().splitlines()[-TAIL_LINES:])
    blocks = read_int(blocks_file) + 1
    write(blocks_file, str(blocks))
    if blocks > MAX_BLOCKS:
        blocks_file.unlink(missing_ok=True)
        return emit({"systemMessage": (
            f"verify gate: `{entry.label}` still fails ({status}) after {MAX_BLOCKS} attempts in {root}. "
            "The change is NOT verified; report its status as Failed or Partially Verified.")})
    return emit({"decision": "block", "reason": (
        f"Verification gate: `{entry.label}` failed in {root} ({status}); attempt {blocks}/{MAX_BLOCKS}.\n"
        "Fix the cause. Do not disable tests, loosen lint or type rules, or swallow errors to make it pass. "
        "If it cannot be fixed, stop and report it as unverified.\n\n"
        f"--- last {TAIL_LINES} lines ---\n{tail}")})


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        root = git_root(Path(payload.get("cwd") or os.getcwd()))
        if root is None:
            return 0
        event = payload.get("hook_event_name")
        if event == "SessionStart":
            return on_session_start(payload, root)
        if event == "Stop":
            return on_stop(payload, root)
        return 0
    except Exception as e:  # report, never hide, a broken gate
        return emit({"systemMessage": f"verify gate hook error ({type(e).__name__}): {e}"})


if __name__ == "__main__":
    sys.exit(main())
