"""The decision ledger: what the person decided, one Markdown file per decision, kept in the repository.

    docs/decisions/D-0007.md
    ---
    id: D-0007
    date: 2026-12-10
    area: chat
    status: active          # active | open (asked, not decided) | superseded
    built: none             # done | partial | none: whether the code does it today
    superseded_by: D-0042   # only when status is superseded
    enforced_by: tests/test_cli_surface.py   # optional: the check that keeps it true
    ---
    Bare `ageha` launches the chat; there is no `chat` subcommand.

    Why: ...

Decisions that lived only in a conversation were lost or silently changed (audit, 2026-12-11): a compaction
summary dropped pending items, a stale note overrode a later decision, a spec author narrowed scope without
asking, a reviewer's wording replaced the person's. The ledger is the durable source. Every role gets the
relevant entries with its task (agentkit/task.py), and the orchestrator reads it at every session start
(hooks/decisions_notice.py). Personal decisions (not for a public repository) use the same format under
~/.config/ageha/decisions/ with ids P-NNNN; they are read by the orchestrator only, never sent to task agents.

A decision changes only by a new decision that supersedes it, decided by the person.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

import yaml

from . import tunables

DIR = "docs/decisions"
AREAS = ("global", "process", "cli", "chat", "bots", "pipeline", "review", "models", "repo", "ui", "privacy")
STATUSES = ("active", "open", "superseded")
BUILT = ("done", "partial", "none")
ID = re.compile(r"^[DP]-[0-9]{4}$")
KEYS = {"id", "date", "area", "status", "built", "superseded_by", "enforced_by"}


class LedgerError(ValueError):
    pass


@dataclass(frozen=True)
class Decision:
    id: str
    date: str
    area: str
    status: str
    built: str
    text: str
    superseded_by: str = ""
    enforced_by: str = ""

    @property
    def statement(self) -> str:
        """The first paragraph: what was decided."""
        return self.text.strip().split("\n\n", 1)[0].replace("\n", " ")


def parse(name: str, text: str) -> Decision:
    """One decision file; raises LedgerError with the file name on any defect."""
    if not text.startswith("---\n"):
        raise LedgerError(f"{name}: must start with '---' front matter")
    end = text.find("\n---", 4)
    if end < 0:
        raise LedgerError(f"{name}: front matter is not closed")
    try:
        meta = yaml.safe_load(text[4:end]) or {}
    except yaml.YAMLError as e:
        raise LedgerError(f"{name}: front matter is not valid YAML: {e}") from e
    if not isinstance(meta, dict):
        raise LedgerError(f"{name}: front matter must be a mapping")
    unknown = set(meta) - KEYS
    if unknown:
        raise LedgerError(f"{name}: unknown keys {sorted(unknown)}")
    fields = {k: "" if meta.get(k) is None else str(meta.get(k)) for k in KEYS}
    if not ID.match(fields["id"]):
        raise LedgerError(f"{name}: id must look like D-0001 (or P-0001 for personal decisions)")
    if Path(name).stem != fields["id"]:
        raise LedgerError(f"{name}: the file name must be the id ({fields['id']}.md)")
    if not re.match(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$", fields["date"]):
        raise LedgerError(f"{name}: date must be YYYY-MM-DD")
    if fields["area"] not in AREAS:
        raise LedgerError(f"{name}: area must be one of {AREAS}")
    if fields["status"] not in STATUSES:
        raise LedgerError(f"{name}: status must be one of {STATUSES}")
    if fields["built"] not in BUILT:
        raise LedgerError(f"{name}: built must be one of {BUILT}")
    if (fields["status"] == "superseded") != bool(fields["superseded_by"]):
        raise LedgerError(f"{name}: superseded_by is required exactly when status is superseded")
    body = text[end + 4:].strip()
    if not body:
        raise LedgerError(f"{name}: the decision text is empty")
    return Decision(fields["id"], fields["date"], fields["area"], fields["status"], fields["built"], body,
                    fields["superseded_by"], fields["enforced_by"])


def check(decisions: list[Decision]) -> list[Decision]:
    """Cross-file rules: unique ids, and superseded_by names an existing decision."""
    ids = [d.id for d in decisions]
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    if dupes:
        raise LedgerError(f"duplicate decision ids: {dupes}")
    known = set(ids)
    for d in decisions:
        if d.superseded_by and d.superseded_by not in known:
            raise LedgerError(f"{d.id}: superseded_by {d.superseded_by} does not exist")
    return sorted(decisions, key=lambda d: d.id)


def load_dir(path: Path, personal: bool = False) -> list[Decision]:
    """A ledger directory: a repository's (D- entries only) or, with personal, the private one (P- entries)."""
    if not path.is_dir():
        return []
    out = []
    for f in sorted(path.iterdir()):
        if f.is_symlink() and _entry(f.name, personal):
            raise LedgerError(f"{f.name}: a decision must be a file, not a link")
        if f.is_file() and _entry(f.name, personal):
            out.append(parse(f.name, f.read_text()))
    return check(out)


def load_at(repo: Path, sha: str) -> list[Decision]:
    """The repository's ledger as of a commit (never a worktree copy an implementer could edit)."""
    p = subprocess.run(["git", "-C", str(repo), "ls-tree", "-z", f"{sha}:{DIR}"], capture_output=True, text=True)
    if p.returncode != 0:
        return []
    out = []
    for item in filter(None, p.stdout.split("\0")):
        meta, name = item.split("\t", 1)
        mode, kind = meta.split()[:2]
        if kind == "blob" and _entry(name):
            if mode == "120000":
                raise LedgerError(f"{name}: a decision must be a file, not a link")
            text = subprocess.run(["git", "-C", str(repo), "show", f"{sha}:{DIR}/{name}"],
                                  capture_output=True, text=True, check=True).stdout
            out.append(parse(name, text))
    return check(out)


def _entry(name: str, personal: bool = False) -> bool:
    """A decision file. Any other file there is a mistake (a typo would silently drop a decision), except
    README.md and dotfiles. A repository holds only D- entries: a personal P- entry copied into one would be
    committed and sent to every task role."""
    if name == "README.md" or name.startswith("."):  # dotfiles: .gitkeep, editor swap files
        return False
    prefix = "P" if personal else "D"
    if not re.match(rf"^{prefix}-[0-9]{{4}}\.md$", name):
        where = "the personal ledger" if personal else DIR
        raise LedgerError(f"{name}: a file in {where} must be named after its id ({prefix}-0001.md)"
                          + ("" if personal or not name.startswith("P-") else
                             "; personal entries belong in ~/.config/ageha/decisions, never in a repository"))
    return True


def personal_dir() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "ageha" / "decisions"


def select(decisions: list[Decision], areas: tuple[str, ...] = ()) -> list[Decision]:
    """The entries a task needs: active and open ones of the given areas plus `global` (all areas when none
    are given). Superseded entries are history, never context."""
    wanted = set(areas) | {"global"} if areas else set(AREAS)
    return [d for d in decisions if d.status != "superseded" and d.area in wanted]


def prompt_section(decisions: list[Decision]) -> str:
    """The ledger as agents read it: open questions they must not settle, then the fixed constraints. Never
    cut: an entry dropped silently is the drift this ledger exists to stop, so too much raises instead (the
    spec must name fewer `areas`)."""
    active = [d for d in decisions if d.status == "active"]
    open_ = [d for d in decisions if d.status == "open"]
    if not active and not open_:
        return ""
    lines = []
    if open_:
        lines.append("OPEN QUESTIONS (the person has not decided these; do not decide them in code or spec):")
        lines += [f"- {d.id} [{d.area}] {d.statement}" for d in open_]
    if active:
        lines.append("DECISIONS (made by the person; fixed constraints. Never contradict one. If the spec or the "
                     "work would, say so and cite its id: that is a reason to stop, not to work around it):")
        lines += [f"- {d.id} [{d.area}] {d.statement}" for d in active]
    text = "\n".join(lines)
    if len(text) > (limit := tunables.value("decisions_prompt_max_chars")):
        raise LedgerError(f"the decisions for this task take {len(text)} characters (limit {limit}); "
                          "name fewer `areas` in the spec")
    return text + "\n\n"


def ids(decisions: list[Decision]) -> tuple[str, ...]:
    return tuple(d.id for d in decisions if d.status == "active")
