"""What merged without the person, and reverting one at once (roadmap team/S6, D-0051).

`unseen` lists the tasks merged through a pull request with no person's approval since the person last looked
(`<state dir>/merged.seen`); `revert` opens and merges a pull request that reverts one. Only a person at a
terminal may revert (human.human_terminal), as only a person may approve.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

from . import events, gitutil, human, store
from .store import Status, Task

def week_before(now: float) -> float:
    """The start of the listing window when there is no seen record, and of `ageha merged --all` (the spec's
    7 days: what is shown, not how work runs)."""
    return now - 7 * 86400


def _seen_file() -> Path:
    return store.ROOT / "merged.seen"


def _merged_event(task_id: str) -> events.Event | None:
    return next((e for e in reversed(events.for_task(task_id)) if e.type == "merged"), None)


def merged_at(task_id: str) -> float | None:
    """When the task's last `merged` event was recorded."""
    e = _merged_event(task_id)
    return e.ts if e else None


def seen_time(now: float) -> float:
    """The time the person last looked; without a record, a week ago."""
    try:
        return float(_seen_file().read_text().strip())
    except (FileNotFoundError, ValueError):
        return week_before(now)


def unseen(now: float, since: float | None = None) -> list[Task]:
    """Tasks merged through a PR without the person (`merged` with human False) after `since` (default: the seen
    time), newest first. Local merges have no PR and are not listed."""
    since = seen_time(now) if since is None else since
    found: list[tuple[float, Task]] = []
    for t in store.all_tasks():
        if t.status is not Status.MERGED:
            continue
        e = _merged_event(t.id)
        if e and e.payload.get("human") is False and e.payload.get("pr") and e.ts > since:
            found.append((e.ts, t))
    return [t for _, t in sorted(found, key=lambda p: p[0], reverse=True)]


def mark_seen(now: float) -> None:
    f = _seen_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_name(f.name + ".tmp")
    tmp.write_text(repr(now))
    tmp.replace(f)


def _gh(*args: str, cwd: Path) -> str:
    p = subprocess.run(["gh", *args], cwd=cwd, capture_output=True, text=True)
    if p.returncode != 0:
        raise SystemExit(f"gh {' '.join(args[:2])} failed: {p.stderr.strip()}")
    return p.stdout


def revert(task_id: str, repo: Path | None = None) -> str:
    """Revert a merged task's commit on its base branch through a pull request that is merged at once; returns
    the PR url. `repo` defaults to the task's repository."""
    if not human.human_terminal():
        raise human.NotHuman("ageha revert must be run by a human in an interactive terminal, not an agent")
    t = store.load(task_id)
    if t.status is not Status.MERGED:
        raise SystemExit(f"{t.short} is {t.status.value}, not merged")
    if not t.merge_commit:
        raise SystemExit(f"{t.short} has no merge commit")
    if not t.pr_url:
        raise SystemExit(f"{t.short} was merged locally, not through a PR")
    if any(e.type == "reverted" for e in events.for_task(t.id)):
        raise SystemExit(f"{t.short} is already reverted")
    repo = Path(repo or t.repo)
    branch = f"revert/{t.short}"
    tmp = Path(tempfile.mkdtemp(prefix="ageha-revert-"))
    wt = tmp / "wt"
    added = False
    try:
        try:
            gitutil.git(repo, "fetch", "-q", "origin", t.base)
            gitutil.git(repo, "worktree", "add", "-q", "--detach", str(wt), f"origin/{t.base}")
            added = True
            parents = gitutil.git(wt, "rev-list", "--parents", "-n", "1", t.merge_commit).split()[1:]
            mainline = ["-m", "1"] if len(parents) == 2 else []
            gitutil.git(wt, *gitutil.identity_args(repo), "revert", "--no-edit", *mainline, t.merge_commit)
            gitutil.git(wt, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
        except gitutil.GitError as e:
            raise SystemExit(str(e)) from None
        out = _gh("pr", "create", "--base", t.base, "--head", branch, "--title", f"Revert: {t.title}",
                  "--body", f"Reverts {t.pr_url} ({t.merge_commit}), requested by the person with ageha revert.",
                  cwd=wt)
        lines = out.strip().splitlines()
        if not lines:
            raise SystemExit("gh pr create printed no PR url")
        url = lines[-1].strip()
        _gh("pr", "merge", url, "--merge", "--author-email", gitutil.author_email(repo), cwd=wt)
        events.append(t.id, "reverted", pr=url, commit=t.merge_commit)
        return url
    finally:
        if added:
            gitutil.git(repo, "worktree", "remove", "--force", str(wt), check=False)
        shutil.rmtree(tmp, ignore_errors=True)
