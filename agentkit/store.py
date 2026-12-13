"""Task state on disk and the append-only ledger used for metrics.

~/.local/state/agent-task/
  tasks/<id>/task.json      current state of one task (rewritten atomically)
  tasks/<id>/spec.md        the contract
  tasks/<id>/logs/          raw agent transcripts (stdout/stderr)
  tasks/<id>/scratch/       reviewer probe area (outside the repository)
  worktrees/<id>/           isolated git worktree on branch agent/<id>
  ledger.jsonl              one line per finished task (terminal status)
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path

ROOT = Path(os.environ.get("AGENTKIT_STATE_DIR")
            or Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "agent-task")


class Status(str, Enum):
    RUNNING = "running"
    CONTRACT_REJECTED = "contract_rejected"  # spec must be revised by the orchestrator
    ESCALATED = "escalated"                  # stopped with a typed reason; its owner (decide.OWNERS) acts next
    NEEDS_HUMAN = "needs_human"              # verified and approved, but the merge policy requires a human
    MERGED = "merged"
    DISCARDED = "discarded"
    ERROR = "error"

    @property
    def terminal(self) -> bool:
        return self in (Status.CONTRACT_REJECTED, Status.MERGED, Status.DISCARDED, Status.ERROR)


@dataclass
class Task:
    id: str
    repo: str
    base: str
    base_sha: str
    mode: str  # "local": merge into the local branch | "remote": through a pull request on the remote
    title: str
    status: Status = Status.RUNNING
    branch: str = ""
    worktree: str = ""
    workmux: str | None = None              # workmux handle when the worktree came from workmux (agentkit/worktrees.py)
    rex_window: str | None = None           # unused since D-0046 (no tab per task); kept to read older tasks
    agent_block: str | None = None          # the Rex pane the implementer works in, when interactive (agentkit/panes.py)
    implementer: str | None = None          # the model that implemented (models.json)
    team: dict = field(default_factory=dict)  # role -> model chosen for this task (agentkit/fit.py)
    implementer_session: str | None = None
    rounds: list[dict] = field(default_factory=list)
    contract: dict | None = None
    human_reasons: list[str] = field(default_factory=list)
    merge_commit: str | None = None
    pr_url: str | None = None
    message: str = ""
    tokens_used: int = 0             # the implementer's fresh tokens (input + output, cache reads excluded)
    stop_reason: str | None = None   # typed stop (docs/ARCHITECTURE.md): no_progress, max_rounds, timeout, ...
    final_patch: str | None = None   # the work as a patch, saved on every stop so nothing is lost
    pid: int | None = None           # the `run` process; a running task whose pid is gone was killed
    resumed_from: str | None = None  # the stopped task whose work this one continues
    context: dict = field(default_factory=dict)  # roadmap step and decisions given to every role (task._context)
    created: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)

    @property
    def dir(self) -> Path:
        return ROOT / "tasks" / self.id

    @property
    def short(self) -> str:
        return short_id(self.id)

    def save(self) -> None:
        self.updated = time.time()
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.dir / "task.json.tmp"
        tmp.write_text(json.dumps(asdict(self), indent=2, ensure_ascii=False, default=str))
        tmp.replace(self.dir / "task.json")

    def finish(self, status: Status, message: str = "") -> None:
        self.status, self.message = status, message
        self.save()
        with (ROOT / "ledger.jsonl").open("a") as f:
            f.write(json.dumps({**asdict(self), "status": status.value}, ensure_ascii=False, default=str) + "\n")


def new_id(title: str, reserve: bool = True) -> str:
    """Unique even for runs of the same spec started in the same second, in parallel (ageha compete): the id's
    task directory is created here with mkdir, which only one process can win. reserve=False only formats."""
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:32] or "task"
    base = f"{time.strftime('%Y%m%d-%H%M%S')}-{slug}"
    if not reserve:
        return base
    (ROOT / "tasks").mkdir(parents=True, exist_ok=True)
    candidate, n = base, 1
    while True:
        try:
            (ROOT / "tasks" / candidate).mkdir()
            return candidate
        except FileExistsError:
            n += 1
            candidate = f"{base}-{n}"


class AmbiguousId(KeyError):
    """A typed task id (a prefix) that matches more than one task; the message names each as `<short> <long>`."""


def short_id(task_id: str) -> str:
    """The id the person types, like a git short hash (D-0059). Derived from the long id, so nothing is stored."""
    return hashlib.sha1(task_id.encode()).hexdigest()[:7]


def resolve(ref: str) -> str:
    """The long id for a long id, a short id, or a unique prefix (at least 4 characters) of either."""
    base = ROOT / "tasks"
    ids = [p.name for p in sorted(base.iterdir()) if (p / "task.json").is_file()] if base.is_dir() else []
    if ref in ids:
        return ref
    matches = [i for i in ids if i.startswith(ref) or short_id(i).startswith(ref)] if len(ref) >= 4 else []
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise KeyError(f"no such task: {ref}")
    raise AmbiguousId(f"ambiguous task id {ref}: " + ", ".join(f"{short_id(i)} {i}" for i in matches))


def pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def load(task_id: str) -> Task:
    f = ROOT / "tasks" / task_id / "task.json"
    if not f.is_file():
        raise KeyError(f"no such task: {task_id}")
    d = json.loads(f.read_text())
    d["status"] = Status(d["status"])
    known = Task.__dataclass_fields__
    if d.get("mode") == "github":  # the earlier name of "remote"
        d["mode"] = "remote"
    return Task(**{k: v for k, v in d.items() if k in known})


def all_tasks() -> list[Task]:
    base = ROOT / "tasks"
    return [load(p.name) for p in sorted(base.iterdir()) if (p / "task.json").is_file()] if base.is_dir() else []


def ledger() -> list[dict]:
    f = ROOT / "ledger.jsonl"
    return [json.loads(line) for line in f.read_text().splitlines() if line.strip()] if f.is_file() else []
