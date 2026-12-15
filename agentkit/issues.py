"""The shared issue store (D-0054): what the manager or the PdM cannot resolve, filed for the improvement bot.

store.ROOT/issues/I-0001.json, one file per issue, written atomically; every change is made under an fcntl lock
on issues/.lock, so two processes never assign the same id or lose an update. Local to this machine, never the
public repository's tracker (D-0044). Agents reach it through `ageha issues` (D-0010).
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import tempfile
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Iterator

from . import events, store

STATES = ("open", "taken", "closed")
WHATS = ("filed", "seen_again", "taken", "comment", "closed")
_NAME = re.compile(r"^I-(\d+)\.json$")


class IssueError(Exception):
    """An unknown issue id, or a change the issue's state does not allow."""


@dataclass
class Issue:
    id: str
    title: str
    body: str
    kind: str
    filed_by: str
    owner: str = ""
    state: str = "open"
    task: str = ""
    key: str = ""
    created: float = 0.0
    updated: float = 0.0
    history: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def root() -> Path:
    return store.ROOT / "issues"


@contextmanager
def _locked() -> Iterator[None]:
    root().mkdir(parents=True, exist_ok=True)
    with open(root() / ".lock", "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _paths() -> list[tuple[int, Path]]:
    if not root().is_dir():
        return []
    found = [(int(m.group(1)), p) for p in root().iterdir() if (m := _NAME.match(p.name))]
    return sorted(found)


def _load(path: Path) -> Issue:
    return Issue(**json.loads(path.read_text(encoding="utf-8")))


def _write(issue: Issue) -> None:
    fd, tmp = tempfile.mkstemp(dir=root(), prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(issue.to_dict(), fh, ensure_ascii=False, indent=1)
        os.replace(tmp, root() / f"{issue.id}.json")
    except BaseException:
        os.unlink(tmp)
        raise


def _record(issue: Issue, who: str, what: str, text: str = "") -> None:
    now = time.time()
    issue.history.append({"ts": now, "who": who, "what": what, "text": text})
    issue.updated = now
    _write(issue)
    if issue.task:
        events.append(issue.task, "issue", id=issue.id, what=what, who=who)


def _get(id: str) -> Issue:
    path = root() / f"{id}.json"
    if not _NAME.match(path.name) or not path.is_file():
        raise IssueError(f"no such issue: {id}")
    return _load(path)


def file(title: str, body: str, kind: str, filed_by: str, task: str = "", key: str = "") -> Issue:
    """A new open issue; an open or taken issue with the same non-empty key gets a `seen_again` entry instead."""
    with _locked():
        paths = _paths()
        if key:
            for _, path in paths:
                issue = _load(path)
                if issue.key == key and issue.state != "closed":
                    _record(issue, filed_by, "seen_again", body)
                    return issue
        n = paths[-1][0] + 1 if paths else 1
        now = time.time()
        issue = Issue(id=f"I-{n:04d}", title=title, body=body, kind=kind, filed_by=filed_by, task=task, key=key,
                      created=now)
        _record(issue, filed_by, "filed")
        return issue


def get(id: str) -> Issue:
    return _get(id)


def all(state: str | None = None) -> list[Issue]:
    """Every issue (or those in `state`), oldest first."""
    issues = [_load(p) for _, p in _paths()]
    return [i for i in issues if state is None or i.state == state]


def take(id: str, owner: str) -> Issue:
    """The issue becomes `taken` by `owner` (a taken issue may change hands; a closed one cannot be taken)."""
    with _locked():
        issue = _get(id)
        if issue.state == "closed":
            raise IssueError(f"issue {id} is closed")
        issue.state, issue.owner = "taken", owner
        _record(issue, owner, "taken")
        return issue


def comment(id: str, who: str, text: str) -> Issue:
    with _locked():
        issue = _get(id)
        _record(issue, who, "comment", text)
        return issue


def close(id: str, who: str, resolution: str) -> Issue:
    with _locked():
        issue = _get(id)
        if issue.state == "closed":
            raise IssueError(f"issue {id} is already closed")
        issue.state = "closed"
        _record(issue, who, "closed", resolution)
        return issue


def one_line(text: str) -> str:
    """`text` on one line: every run of whitespace, newlines included, as one space."""
    return " ".join(text.split())
