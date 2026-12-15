"""Dependencies installed from the repository's lockfiles by fixed commands, outside the implementer's sandbox
(environment/S5, D-0067). The model never chooses or runs them, and they run no code, configuration or URL the
model wrote: bundler only before the task's first implement call, on a worktree still equal to the base commit and
with an empty app config of the harness's own (git-ignored files such as .bundle/config are invisible to
`git status`); npm only with the base commit's package-lock.json and .npmrc and with lifecycle scripts off.
Frozen installs never write a lockfile, so an install leaves no tracked change."""
from __future__ import annotations

import hashlib
import os
import subprocess
import tempfile
from pathlib import Path

from . import gitutil, toolchain, tunables
from .verify import Result

# The dependency files: a change to any of them installs again.
INPUTS = ("Gemfile", "Gemfile.lock", "package.json", "package-lock.json", ".npmrc")

BUNDLE, NPM = ("bundle", "install"), ("npm", "ci")
NPM_PINNED = ("package-lock.json", ".npmrc")

BRIEF = ("\n\nDependencies are installed for you from the base commit's Gemfile.lock and package-lock.json before "
         "your turn and before verification (npm without install scripts). You have no network and cannot add or "
         "upgrade a dependency: do not edit Gemfile, Gemfile.lock, package-lock.json or .npmrc; if the spec needs a "
         "new dependency, end with a consult of kind `missing-info`.")

IMPLEMENTED = ("the implementer has run in this task (the Gemfile is Ruby and git-ignored files such as "
               ".bundle/config may have been written)")


def commands(root: Path) -> list[tuple[str, ...]]:
    """Selected by lockfile only: a Gemfile without Gemfile.lock selects nothing (a frozen install refuses it)."""
    out = []
    if (root / "Gemfile.lock").is_file():
        out.append(BUNDLE)
    if (root / "package-lock.json").is_file():
        out.append(NPM)
    return out


def fingerprint(root: Path) -> str:
    h = hashlib.sha256()
    for name in INPUTS:
        p = root / name
        if p.is_file():
            data = p.read_bytes()
            h.update(f"{name}\0{len(data)}\0".encode())
            h.update(data)
    return h.hexdigest()


def _at_base(root: Path, base_sha: str, path: str) -> bytes | None:
    p = subprocess.run(["git", "-C", str(root), "show", f"{base_sha}:{path}"], capture_output=True,
                       stdin=subprocess.DEVNULL)
    return p.stdout if p.returncode == 0 else None


def _gate(root: Path, argv: tuple[str, ...], base_sha: str, implemented: bool) -> str | None:
    """Why the command must not run, or None."""
    if argv == BUNDLE:
        if implemented:
            return IMPLEMENTED
        if gitutil.rev(root, "HEAD") != base_sha or not gitutil.is_clean(root):
            return "the worktree differs from the base commit (the Gemfile is Ruby and may load any repository file)"
        return None
    for name in NPM_PINNED:
        p = root / name
        if (p.read_bytes() if p.is_file() else None) != _at_base(root, base_sha, name):
            return f"{name} differs from the base commit"
    return None


def _run(argv: tuple[str, ...], root: Path, env: dict) -> Result:
    label, timeout = " ".join(argv), tunables.value("verify_timeout_s")
    try:
        p = subprocess.run(argv, cwd=root, env=env, capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return Result(False, label, f"timed out after {timeout}s", "")
    except OSError as e:
        return Result(False, label, f"{label} failed: {e}", "")
    tail = "\n".join((p.stdout + p.stderr).rstrip().splitlines()[-tunables.value("verify_tail_lines"):])
    return Result(p.returncode == 0, label, f"exit {p.returncode}", tail)


def install(root: Path, env: dict, base_sha: str, implemented: bool) -> tuple[Result | None, list[str]]:
    """Run the gated install commands in order, outside any sandbox: (the first failure, or ok with the labels run,
    or None when nothing ran; the skipped commands as "label: reason"). `implemented`: an implement call of the
    task has started, so bundler does not run."""
    tc = toolchain.detect(root, env)
    path = os.pathsep.join([*tc.path, env.get("PATH", "")]) if tc.path else env.get("PATH", "")
    base_env = {**env, "PATH": path}
    ran, skipped = [], []
    for argv in commands(root):
        why = _gate(root, argv, base_sha, implemented)
        if why is not None:
            skipped.append(f"{' '.join(argv)}: {why}")
            continue
        if argv == BUNDLE:
            # an empty app config of the harness's own: no .bundle/config in the worktree is read
            with tempfile.TemporaryDirectory(prefix="ageha-bundle-") as app_config:
                r = _run(argv, root, {**base_env, "BUNDLE_FROZEN": "true", "BUNDLE_GEMFILE": str(root / "Gemfile"),
                                      "BUNDLE_APP_CONFIG": app_config})
        else:
            r = _run(argv, root, {**base_env, "npm_config_ignore_scripts": "true"})
        if not r.ok:
            return r, skipped
        ran.append(r.label)
    return (Result(True, ", ".join(ran), "ok", "") if ran else None), skipped
