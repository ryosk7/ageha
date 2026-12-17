"""Thin, typed wrappers over git. Every call raises GitError on failure."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path


class GitError(RuntimeError):
    pass


def git(cwd: Path, *args: str, check: bool = True) -> str:
    p = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)
    if check and p.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed in {cwd}: {p.stderr.strip()}")
    return p.stdout.strip()


def toplevel(path: Path) -> Path:
    return Path(git(path, "rev-parse", "--show-toplevel"))


def rev(cwd: Path, ref: str) -> str:
    return git(cwd, "rev-parse", "--verify", f"{ref}^{{commit}}")


def current_branch(cwd: Path) -> str | None:
    out = git(cwd, "symbolic-ref", "--quiet", "--short", "HEAD", check=False)
    return out or None


def is_clean(cwd: Path) -> bool:
    return git(cwd, "status", "--porcelain") == ""


AGENT_NAME, AGENT_EMAIL = "agent-task", "agent-task@localhost"


def _identity(cwd: Path) -> tuple[str, str, bool]:
    """(name, email, explicit): the identity commits use, and whether it must be passed via -c."""
    from . import settings
    name, email = settings.get("commit_name", cwd), settings.get("commit_email", cwd)
    if name and email:
        return name, email, True
    git_name, git_email = git(cwd, "config", "user.name", check=False), git(cwd, "config", "user.email", check=False)
    if git_name and git_email:
        return git_name, git_email, False
    return AGENT_NAME, AGENT_EMAIL, True


def identity_args(cwd: Path) -> list[str]:
    """Commit as the person chosen in the settings (commit_name and commit_email, per project or overall), else
    as the repository's configured user. Fall back to the agent identity when neither is there."""
    name, email, explicit = _identity(cwd)
    return ["-c", f"user.name={name}", "-c", f"user.email={email}"] if explicit else []


def author_email(cwd: Path) -> str:
    """The email address `identity_args` commits as."""
    return _identity(cwd)[1]


# Build and test byproducts the harness itself creates by running `make verify` between rounds. They are never the
# implementer's change: committing them put __pycache__/*.pyc outside allowed_paths in every round, and the
# reviewers blocked on files the implementer could not keep out (2026-12-09, a 2-way compete on clamp()).
# Pathspec excludes add to the repository's own .gitignore instead of replacing anything.
ARTIFACT_EXCLUDES = tuple(f":(exclude,glob){g}" for g in (
    "**/__pycache__/**", "**/*.py[co]", "**/.pytest_cache/**", "**/.mypy_cache/**", "**/.ruff_cache/**"))


# Dotfiles and directories the OS sandbox protecting the implementer's working directory creates as empty
# placeholders (seen 2026-12-12: .bashrc, .mcp.json, .idea, .vscode and the .claude/ entries). `git add -A`
# staged them in every round, putting 23 files outside allowed_paths in the scope check (PR #50 went to the
# person over them). Repository-relative.
SANDBOX_PLACEHOLDERS = (
    ".bash_profile", ".bashrc", ".profile", ".zshrc", ".zprofile",
    ".gitconfig", ".gitmodules", ".ripgreprc", ".mcp.json", ".idea", ".vscode",
    ".claude/agents", ".claude/commands", ".claude/hooks", ".claude/launch.json", ".claude/loop.md",
    ".claude/output-styles", ".claude/routines", ".claude/scheduled_tasks.json",
    ".claude/settings.json", ".claude/settings.local.json", ".claude/skills", ".claude/workflows",
)


def _newly_added_empty(cwd: Path, name: str) -> bool:
    """The index holds `name` as the empty blob and HEAD does not track it (or there is no HEAD yet): this add
    staged a sandbox placeholder. The criterion is the staged blob, never the file on disk: a placeholder with
    content is the person's file, and one HEAD already tracks is the repository's own file."""
    if git(cwd, "rev-parse", "--verify", "-q", f"HEAD:{name}", check=False):
        return False
    return git(cwd, "cat-file", "-s", f":{name}", check=False) == "0"


def stage_all(cwd: Path) -> None:
    git(cwd, "add", "-A", "--", ".", *ARTIFACT_EXCLUDES)
    # The add staged the sandbox placeholders (SANDBOX_PLACEHOLDERS) as the empty blob. Take the ones it newly
    # added back out of the index; a placeholder HEAD tracks, or staged with any content, stays as staged. An
    # empty directory is never staged by git, so it needs nothing.
    for name in SANDBOX_PLACEHOLDERS:
        if _newly_added_empty(cwd, name):
            git(cwd, "rm", "--cached", "-q", "--ignore-unmatch", "--", name)


def commit_all(cwd: Path, message: str) -> bool:
    """Stage everything except build byproducts and commit. Returns False if there was nothing to commit."""
    stage_all(cwd)
    if git(cwd, "diff", "--cached", "--name-only") == "":
        return False
    git(cwd, *identity_args(cwd), "commit", "-q", "--no-verify", "-m", message)
    return True


def patch(cwd: Path, base: str) -> str:
    """Everything in the worktree relative to `base`, committed or not, untracked files included (no byproducts)."""
    stage_all(cwd)
    return git(cwd, "diff", "--cached", "--binary", base)


def discard_changes(cwd: Path) -> None:
    git(cwd, "reset", "-q", "--hard")
    git(cwd, "clean", "-qfd")


@dataclass(frozen=True)
class Change:
    status: str  # A, M, D, R (rename collapsed to its letter)
    path: str
    old_path: str | None = None


def changes(cwd: Path, base: str, head: str = "HEAD") -> list[Change]:
    out = git(cwd, "diff", "--name-status", "-M", f"{base}...{head}")
    result = []
    for line in out.splitlines():
        parts = line.split("\t")
        letter = parts[0][0]
        if letter == "R":
            result.append(Change("R", parts[2], parts[1]))
        else:
            result.append(Change(letter, parts[1]))
    return result


def diff(cwd: Path, base: str, head: str = "HEAD") -> str:
    return git(cwd, "diff", "-M", f"{base}...{head}")


def worktree_for_branch(repo: Path, branch: str) -> Path | None:
    """The worktree that has `branch` checked out, if any."""
    current: Path | None = None
    for line in git(repo, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            current = Path(line[len("worktree "):])
        elif line == f"branch refs/heads/{branch}":
            return current
    return None


def remote_url(repo: Path, remote: str = "origin") -> str | None:
    return git(repo, "remote", "get-url", remote, check=False) or None
