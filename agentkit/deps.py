"""Dependencies installed from the repository's lockfiles by fixed commands, outside the implementer's sandbox
(environment/S5, D-0067). The model never chooses or runs them, and they run no code, configuration or URL the
model wrote: bundler only before the task's first implement call, on a worktree still equal to the base commit and
with an empty app config of the harness's own (git-ignored files such as .bundle/config are invisible to
`git status`); npm only with the base commit's package-lock.json and .npmrc (or the lock `resolve` produced) and
with lifecycle scripts off. Frozen installs never write a lockfile, so an install leaves no tracked change.
Upgrades the implementer asks for (REQUEST) are resolved in a clean checkout of the base commit: bundler there only
with the base Gemfile and tree, npm only with registry ranges of names the base already has."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from . import gitutil, toolchain, tunables
from .verify import Result

# The dependency files: a change to any of them installs again.
INPUTS = ("Gemfile", "Gemfile.lock", "package.json", "package-lock.json", ".npmrc")

BUNDLE, NPM = ("bundle", "install"), ("npm", "ci")
NPM_PINNED = ("package-lock.json", ".npmrc")
PLAYWRIGHT = ("node_modules/.bin/playwright", "install", "chromium")
PLAYWRIGHT_PACKAGES = ("node_modules/playwright", "node_modules/@playwright/test")

REQUEST = ".ageha/deps-request.json"
RESOLVED = ("Gemfile.lock", "package-lock.json", REQUEST)  # the files `resolve` may change in the worktree
GEM_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
# a registry range or tag: no URL, git, file or alias; no leading "." (npm reads ".", "..", "./x" as a directory)
NPM_RANGE = re.compile(r"(?!\.)[0-9A-Za-z.^~<>=|*+ -]{1,64}")
NPM_FIELDS = ("dependencies", "devDependencies", "optionalDependencies", "overrides")

BRIEF = ("\n\nDependencies are installed for you from the base commit's Gemfile.lock and package-lock.json before "
         "your turn and before verification (npm without install scripts). You have no network and never edit "
         f"Gemfile, Gemfile.lock, package-lock.json or .npmrc. To upgrade dependencies, write {REQUEST} as "
         '{"bundler": ["gem", ...], "npm": true} (both keys optional): gem names already in Gemfile.lock, and/or '
         '"npm": true after changing version ranges of existing entries in package.json dependencies, '
         "devDependencies, optionalDependencies or overrides; the harness resolves the lockfiles before "
         "verification. If the spec needs a new dependency, end with a consult of kind `missing-info`.")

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


def _gate(root: Path, argv: tuple[str, ...], base_sha: str, implemented: bool, npm_lock: str | None = None
          ) -> str | None:
    """Why the command must not run, or None."""
    if argv == BUNDLE:
        if implemented:
            return IMPLEMENTED
        if gitutil.rev(root, "HEAD") != base_sha or not gitutil.is_clean(root):
            return "the worktree differs from the base commit (the Gemfile is Ruby and may load any repository file)"
        return None
    for name in NPM_PINNED:
        p = root / name
        data = p.read_bytes() if p.is_file() else None
        if name == "package-lock.json" and npm_lock is not None and data is not None \
                and hashlib.sha256(data).hexdigest() == npm_lock:
            continue  # the lock `resolve` produced from the base
        if data != _at_base(root, base_sha, name):
            return f"{name} differs from the base commit"
    return None


def _base_gems(root: Path, base_sha: str) -> set[str]:
    """The gem names in the base commit's Gemfile.lock (its spec lines, `    name (version)`)."""
    lock = (_at_base(root, base_sha, "Gemfile.lock") or b"").decode(errors="replace")
    return {m.group(1) for m in re.finditer(r"^ {4}([^ (]+) \(", lock, re.M)}


def read_request(root: Path, base_sha: str) -> tuple[list[str], bool, list[str]]:
    """REQUEST in `root`: (the gems to upgrade: valid names in the base Gemfile.lock; whether npm is asked for;
    the ignored items, named)."""
    try:
        req = json.loads((root / REQUEST).read_text())
    except (OSError, ValueError):
        req = None
    if not isinstance(req, dict):
        return [], False, [f"{REQUEST}: not a JSON object"]
    gems, ignored, known = [], [], _base_gems(root, base_sha)
    names = req.get("bundler", [])
    for name in names if isinstance(names, list) else [names]:
        if isinstance(name, str) and GEM_NAME.fullmatch(name) and name in known:
            gems.append(name)
        else:
            ignored.append(f"gem {name!r}: not a gem in the base Gemfile.lock")
    ignored += [f"{REQUEST}: {k!r}" for k in req if k not in ("bundler", "npm")]
    return list(dict.fromkeys(gems)), req.get("npm") is True, ignored


def _json(data: bytes | None) -> dict | None:
    try:
        v = json.loads(data) if data is not None else None
    except ValueError:
        return None
    return v if isinstance(v, dict) else None


def npm_changes(root: Path, base_sha: str) -> tuple[dict, list[str]]:
    """The accepted package.json changes against the base, {field: {name: range}}: a changed string value of a
    name the base already has under NPM_FIELDS that is a registry range or tag; and every other difference,
    named."""
    p = root / "package.json"
    new, old = _json(p.read_bytes() if p.is_file() else None), _json(_at_base(root, base_sha, "package.json"))
    if new is None or old is None:
        return {}, ["package.json: missing or not a JSON object, here or in the base commit"]
    accepted: dict = {}
    ignored = [f"package.json: {k!r}" for k in sorted(new.keys() | old.keys())
               if new.get(k) != old.get(k) and k not in NPM_FIELDS]
    for field in NPM_FIELDS:
        a, b = new.get(field, {}), old.get(field, {})
        if a == b:
            continue
        if not isinstance(a, dict) or not isinstance(b, dict):
            ignored.append(f"package.json: {field!r}")
            continue
        for name in sorted(a.keys() | b.keys()):
            v = a.get(name)
            if v == b.get(name):
                continue
            if name in b and isinstance(v, str) and NPM_RANGE.fullmatch(v):
                accepted.setdefault(field, {})[name] = v
            else:
                ignored.append(f"package.json: {field}.{name}")
    return accepted, ignored


def _env(root: Path, env: dict) -> dict:
    """env with the repository's detected toolchain bins first on PATH."""
    tc = toolchain.detect(root, env)
    return {**env, "PATH": os.pathsep.join([*tc.path, env.get("PATH", "")]) if tc.path else env.get("PATH", "")}


def resolve(root: Path, env: dict, base_sha: str) -> tuple[Result | None, str | None]:
    """The upgrades REQUEST in `root` asks for, resolved in a temp checkout of the base commit outside any sandbox
    and with network, and the new lockfiles copied into `root`: (None, None) when there is no REQUEST; else (the
    first failure with nothing copied, or ok naming what was ignored; the sha256 of the package-lock.json
    copied, or None). REQUEST is deleted either way: a failed request is not retried unless written again."""
    if not (root / REQUEST).is_file():
        return None, None
    try:
        gems, npm, ignored = read_request(root, base_sha)
        accepted, npm_ignored = npm_changes(root, base_sha) if npm else ({}, [])
        ignored += npm_ignored
        ran, lock = [], None
        with tempfile.TemporaryDirectory(prefix="ageha-deps-") as tmp:
            co = Path(tmp) / "base"
            add = subprocess.run(["git", "-C", str(root), "worktree", "add", "--detach", str(co), base_sha],
                                 capture_output=True, text=True, stdin=subprocess.DEVNULL)
            if add.returncode != 0:
                return Result(False, "git worktree add", f"exit {add.returncode}", add.stderr.strip()), None
            try:
                base_env = _env(co, env)
                base_env.pop("BUNDLE_FROZEN", None)
                if gems:
                    with tempfile.TemporaryDirectory(prefix="ageha-bundle-") as app_config:
                        benv = {**base_env, "BUNDLE_GEMFILE": str(co / "Gemfile"), "BUNDLE_APP_CONFIG": app_config}
                        for argv, e in ((("bundle", "lock", "--update", *gems, "--conservative"), benv),
                                        (BUNDLE, {**benv, "BUNDLE_FROZEN": "true"})):
                            r = _run(argv, co, e)
                            if not r.ok:
                                return r, None
                            ran.append(r.label)
                if accepted:
                    pkg = _json(_at_base(root, base_sha, "package.json")) or {}
                    for field, values in accepted.items():
                        pkg[field].update(values)
                    (co / "package.json").write_text(json.dumps(pkg, indent=2) + "\n")
                    r = _run(("npm", "install", "--package-lock-only", "--ignore-scripts"), co,
                             {**base_env, "npm_config_ignore_scripts": "true"})
                    if not r.ok:
                        return r, None
                    ran.append(r.label)
                if gems:
                    shutil.copyfile(co / "Gemfile.lock", root / "Gemfile.lock")
                if accepted:
                    shutil.copyfile(co / "package-lock.json", root / "package-lock.json")
                    lock = hashlib.sha256((root / "package-lock.json").read_bytes()).hexdigest()
            finally:
                subprocess.run(["git", "-C", str(root), "worktree", "remove", "--force", str(co)],
                               capture_output=True, stdin=subprocess.DEVNULL)
                subprocess.run(["git", "-C", str(root), "worktree", "prune"], capture_output=True,
                               stdin=subprocess.DEVNULL)
        summary = "ok" + (f"; ignored: {'; '.join(ignored)}" if ignored else "")
        return Result(True, ", ".join(ran) or "dependency request", summary, ""), lock
    finally:
        (root / REQUEST).unlink(missing_ok=True)


def _playwright(root: Path) -> bool:
    lock = _json((root / "package-lock.json").read_bytes()) or {}
    packages = lock.get("packages")
    return isinstance(packages, dict) and any(k in packages for k in PLAYWRIGHT_PACKAGES)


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


def install(root: Path, env: dict, base_sha: str, implemented: bool, npm_lock: str | None = None
            ) -> tuple[Result | None, list[str]]:
    """Run the gated install commands in order, outside any sandbox: (the first failure, or ok with the labels run,
    or None when nothing ran; the skipped commands as "label: reason"). `implemented`: an implement call of the
    task has started, so bundler does not run. `npm_lock`: the sha256 of the package-lock.json `resolve` produced,
    accepted besides the base's. Right after an npm ci that rebuilt node_modules from a lockfile with Playwright,
    its chromium is installed."""
    base_env = _env(root, env)
    ran, skipped = [], []
    for argv in commands(root):
        why = _gate(root, argv, base_sha, implemented, npm_lock)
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
        if r.ok and argv == NPM and _playwright(root):
            ran.append(r.label)
            r = _run(PLAYWRIGHT, root, {**base_env, "npm_config_ignore_scripts": "true"})
        if not r.ok:
            return r, skipped
        ran.append(r.label)
    return (Result(True, ", ".join(ran), "ok", "") if ran else None), skipped
