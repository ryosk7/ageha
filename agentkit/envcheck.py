"""`ageha env check` (roadmap environment/S1, D-0067): does the repository's toolchain, git and verify command run
inside the exact sandbox the implementer gets?

The implementer's sandbox only exists inside a model CLI call (agentkit/runtimes.py), and the implementer never
works in the person's checkout but in a linked worktree (worktrees.create). So the check makes a temporary
linked worktree the same way, makes one call with the implementer's access level in it, asks the model to run
each probe exactly as given, and removes the worktree again whatever happens.
"""

from __future__ import annotations

import json
import secrets
import shlex
from pathlib import Path

from . import runtimes, store, worktrees
from .verify import find_entrypoint

SCHEMA = {
    "type": "object",
    "properties": {"results": {"type": "array", "items": {
        "type": "object",
        "properties": {"name": {"type": "string"}, "exit_code": {"type": ["integer", "null"]},
                       "output": {"type": "string"}},
        "required": ["name", "exit_code", "output"]}}},
    "required": ["results"],
}

# (root file, probes it brings); checked in this order
_TOOLCHAINS = (
    (("Gemfile",), (("ruby", "ruby -v"), ("bundle", "bundle -v"), ("bundle check", "bundle check"))),
    (("package.json",), (("node", "node -v"), ("npm", "npm -v"))),
    (("pyproject.toml", "requirements.txt", "setup.py"), (("python", "python3 -V"),)),
    (("go.mod",), (("go", "go version"),)),
    (("Cargo.toml",), (("cargo", "cargo -V"),)),
)


def probes(repo: Path, with_verify: bool = False) -> list[tuple[str, str]]:
    out = [("git", "git status --short")]
    for files, cmds in _TOOLCHAINS:
        if any((repo / f).is_file() for f in files):
            out.extend(cmds)
    if with_verify:
        entry = find_entrypoint(repo)
        if entry is not None:
            out.append(("verify", shlex.join(entry.argv)))
    return out


def prompt(ps: list[tuple[str, str]]) -> str:
    listing = "\n".join(f"- name: {name}\n  command: {cmd}" for name, cmd in ps)
    return ("This is an environment check. Run each command below with the Bash tool exactly as given, one Bash "
            "call per command, in this order. Do nothing else and change no file.\n\n" + listing + "\n\n"
            "Report every command by its name: exit_code is the command's exit code, or null when the tool "
            "refused it or the call was denied (then output is the refusal text); output is the last 5 lines "
            "of its output.")


def check(repo: Path, model, log_dir: Path, with_verify: bool = False) -> list[dict]:
    """One dict per probe, in probe order: name, command, exit_code, output."""
    ps = probes(repo, with_verify)
    name = "envcheck-" + secrets.token_hex(4)
    branch = "ageha/" + name
    wt = worktrees.create(repo, branch, name, "HEAD", store.ROOT / "worktrees" / name)
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        reply = runtimes.call(model, runtimes.Request(prompt(ps), Path(wt.path), log_dir / "envcheck.txt",
                                                      schema=SCHEMA, access="edit"))
    finally:
        worktrees.remove(repo, wt.path, wt.handle, branch, delete_branch=True)
    reported = {r.get("name"): r for r in ((reply.structured or {}).get("results") or []) if isinstance(r, dict)}
    out = []
    for pname, cmd in ps:
        r = reported.get(pname)
        out.append({"name": pname, "command": cmd,
                    "exit_code": r.get("exit_code") if r else None,
                    "output": str(r.get("output", "")) if r else "not reported"})
    return out


def classify(result: dict) -> str:
    """The first rule that matches, in this order: ok, denied, not found, sandbox, failed.

    denied: a null exit (the tool refused) with a refusal word, or any non-zero or null exit whose output says
    "requires approval" (the words of Claude Code's refusal), in any case."""
    code, text = result.get("exit_code"), str(result.get("output", ""))
    low = text.lower()
    if code == 0:
        return "ok"
    if code is None and any(w in low for w in ("permission", "denied", "not allowed")):
        return "denied"
    if "requires approval" in low:
        return "denied"
    if code == 127 or "command not found" in low or "no such file" in low:
        return "not found"
    if any(w in text for w in ("Operation not permitted", "Read-only file system", "bwrap")):
        return "sandbox"
    return "failed"


def lines(results: list[dict]) -> list[str]:
    out = []
    for r in results:
        out.append(f"{r['name']} {classify(r)} {r['command']}")
        if classify(r) != "ok":
            last = [ln for ln in str(r.get("output", "")).splitlines() if ln.strip()]
            out.append("    " + (last[-1] if last else json.dumps(r.get("exit_code"))))
    return out
