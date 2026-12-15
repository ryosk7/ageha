"""Bots: folders the person owns, under settings.base_dir() / "bots" / <name>/.

A bot is one folder: its role written once in AGENTS.md (YAML front matter -- name, title, role,
tools, needs, and optionally the issue kinds it owns, its triggers and the inputs the harness gathers for it -- plus a Markdown body, the role's instructions) and a generated one-line CLAUDE.md
that loads it. Codex reads AGENTS.md itself; Claude Code does not, so CLAUDE.md contains @AGENTS.md.
`ensure_defaults` seeds the repository's bots/templates/*.md into the person's bots dir without
ever overwriting what they wrote.
"""

from __future__ import annotations

import builtins
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

import yaml

from . import registry, settings

ROLES = ("chief", "scout", "architect", "critic", "builder", "judge", "custom")
TOOLS = ("none", "read", "probe")
NAME = re.compile(r"^[a-z][a-z0-9-]{0,23}$")
KIND = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
TRIGGERS = ("daily", "weekly")
INPUTS = ("hygiene", "issues", "roadmap", "record")
TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "bots" / "templates"
CLAUDE_MD = "@AGENTS.md\n"


class BotError(ValueError):
    """An AGENTS.md that does not fit; the message names the file and what is wrong."""


@dataclass(frozen=True)
class Bot:
    name: str
    title: str
    role: str
    tools: str
    needs: dict
    instructions: str
    dir: Path
    owns: tuple[str, ...] = ()
    triggers: tuple[str, ...] = ()
    inputs: tuple[str, ...] = ()


def _write(f: Path, text: str) -> None:
    f.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(f.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as w:
            w.write(text)
        os.chmod(tmp, 0o644)  # mkstemp makes it 0600; a person's file would be 0644
        os.replace(tmp, f)
    except BaseException:
        os.unlink(tmp)
        raise


def _read(f: Path) -> str:
    """The file's text; BotError naming the file when it is not valid UTF-8. utf-8-sig reads plain
    UTF-8 too, only stripping a BOM that some editors add in front of the front matter."""
    try:
        return f.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as e:
        raise BotError(f"{f}: not valid UTF-8: {e}") from e


def _create_if_absent(f: Path, text: str) -> bool:
    """Create `f` with `text` without ever overwriting an existing file; True when created.

    The text goes to a temp file in the same folder first, and os.link makes it `f`: readers
    never see an empty or half-written `f`, and a crash between the two only leaves a temp file,
    never a broken `f`. When the person saved `f` between our look and the link, the link fails
    with FileExistsError: theirs is kept, and `f` is not counted as created. An existing `f`
    needs no write access at all (nothing is written and no temp file is made).
    """
    if f.is_file():
        return False  # already there: nothing to do, and in particular no write access needed
    fd, tmp = tempfile.mkstemp(dir=str(f.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as w:
            w.write(text)
        os.chmod(tmp, 0o644)  # mkstemp makes it 0600; a person's file would be 0644
        os.link(tmp, f)
    except FileExistsError:
        return False  # the person saved it after our look: theirs is kept, not created
    finally:
        os.unlink(tmp)
    return True


def _parse(text: str, f: Path) -> Bot:
    def bad(msg: str) -> BotError:
        return BotError(f"{f}: {msg}")

    if not text.startswith("---\n"):
        raise bad("must start with a '---' YAML front matter block (name, title, role)")
    m = re.search(r"(?m)^---$", text[4:])  # the closing fence is a line of exactly '---'
    if not m:
        raise bad("front matter is not closed with a '---' line")
    try:
        meta = yaml.safe_load(text[4:m.start() + 4])
    except Exception as e:
        # PyYAML's failures are not one type: YAMLError for most, but a bare ValueError for
        # impossible timestamps, a bare KeyError for an invalid explicitly tagged bool,
        # RecursionError for deep nesting. Anything safe_load raises here is "not our YAML".
        raise bad(f"front matter is not valid YAML: {e}") from e
    if meta is None:  # empty front matter: the keys are missing, not the mapping
        meta = {}
    if not isinstance(meta, dict):
        raise bad("front matter must be a mapping")
    unknown = set(meta) - {"name", "title", "role", "tools", "needs", "owns", "triggers", "inputs"}
    if unknown:
        raise bad(f"unknown front matter keys: {sorted(unknown, key=repr)}")  # keys may not be strings
    name = meta.get("name")
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise bad(f"name must match {NAME.pattern}")
    if name != f.parent.name:
        raise bad(f"name {name!r} does not match the folder name {f.parent.name!r}")
    title = meta.get("title")
    if not isinstance(title, str) or not title.strip():
        raise bad("title must be a non-empty string")
    role = meta.get("role")
    if role not in ROLES:
        raise bad(f"role must be one of {', '.join(ROLES)}")
    tools = meta.get("tools", "none")
    if tools not in TOOLS:
        raise bad(f"tools must be one of {', '.join(TOOLS)}")
    needs = meta.get("needs", {})
    if not isinstance(needs, dict):
        raise bad("needs must be a mapping from trait to a minimum integer")
    for k, v in needs.items():
        if k not in registry.TRAITS:
            raise bad(f"needs: unknown trait {k!r}; known: {list(registry.TRAITS)}")
        if isinstance(v, bool) or not isinstance(v, int):
            raise bad(f"needs[{k!r}]: {v!r} is not an integer")
    owns = meta.get("owns", [])
    if not isinstance(owns, list) or not builtins.all(isinstance(k, str) and KIND.fullmatch(k) for k in owns):
        raise bad(f"owns must be a list of issue kinds, each matching {KIND.pattern}")
    triggers = meta.get("triggers", [])
    if not isinstance(triggers, list) or not builtins.all(_trigger_ok(t) for t in triggers):
        raise bad(f"triggers must be a list, each one of {', '.join(TRIGGERS)} or event:<issue kind>")
    inputs = meta.get("inputs", [])
    if not isinstance(inputs, list) or not builtins.all(isinstance(i, str) and i in INPUTS for i in inputs):
        raise bad(f"inputs must be a list, each one of {', '.join(INPUTS)}")
    body = text[m.end() + 4:].lstrip("\n")
    if not body.strip():
        raise bad("the body (the role's instructions) is empty")
    return Bot(name=name, title=title, role=role, tools=tools, needs=dict(needs),
               instructions=body.strip(), dir=f.parent, owns=tuple(owns), triggers=tuple(triggers),
               inputs=tuple(dict.fromkeys(inputs)))


def _trigger_ok(t: object) -> bool:
    if not isinstance(t, str):
        return False
    return t in TRIGGERS or (t.startswith("event:") and KIND.fullmatch(t.removeprefix("event:")) is not None)


def load(name: str) -> Bot:
    """The bot in bots/<name>/; BotError when the name is not one we could store or its AGENTS.md is broken."""
    f = settings.base_dir() / "bots" / name / "AGENTS.md"
    if not NAME.fullmatch(name):
        raise BotError(f"{f}: name must match {NAME.pattern}")
    if not f.is_file():
        raise BotError(f"{f}: no such bot")
    return _parse(_read(f), f)


def all() -> list[Bot]:
    """Every bot under settings.base_dir() / "bots" sorted by name; a folder without AGENTS.md is skipped."""
    root = settings.base_dir() / "bots"
    if not root.is_dir():
        return []
    return [_parse(_read(d / "AGENTS.md"), d / "AGENTS.md")
            for d in sorted(root.iterdir())
            if d.is_dir() and (d / "AGENTS.md").is_file()]


def ensure_defaults() -> list[str]:
    """Seed the repository's bots/templates/*.md into the person's bots dir.

    For every template (the file name is the bot's name): create the folder, write AGENTS.md from
    it only when it does not exist, create memory/. In every bot folder -- any folder under the
    bots dir, with or without an AGENTS.md (all() skips the latter for loading, but the wrapper
    belongs to the folder) -- write the generated CLAUDE.md with exactly `@AGENTS.md`, rewritten
    when it differs. Returns the names whose AGENTS.md was written.
    """
    root = settings.base_dir() / "bots"
    root.mkdir(parents=True, exist_ok=True)
    created = []
    for t in sorted(TEMPLATE_DIR.glob("*.md")):
        name = t.name.removesuffix(".md")
        d = root / name
        d.mkdir(exist_ok=True)
        # the template is linked in, never written over an existing file: a person saving
        # AGENTS.md at the same moment is never overwritten (their file is kept, the bot is
        # not counted as created), and an already initialized bot folder (read-only or not)
        # needs no write access at all on a later call
        if _create_if_absent(d / "AGENTS.md", t.read_text(encoding="utf-8")):
            created.append(name)
        (d / "memory").mkdir(exist_ok=True)
    for d in sorted(root.iterdir()):
        if d.is_dir():
            claude = d / "CLAUDE.md"
            # compare raw bytes: read_text() normalizes CRLF to LF and would hide a CRLF file
            if not claude.is_file() or claude.read_bytes() != CLAUDE_MD.encode("utf-8"):
                _write(claude, CLAUDE_MD)
    return created


def owner(kind: str) -> Bot | None:
    """The first bot by name whose `owns` has `kind`."""
    return next((b for b in all() if kind in b.owns), None)


def hire(draft: Path) -> Bot:
    """Make the drafted bot at `draft` (<folder>/AGENTS.md) a bot of the person's bots dir.

    Refused with BotError, changing nothing, when the draft is missing or broken, a bot of that name exists, or
    another bot already owns one of its kinds. A bots/<name>/ folder without AGENTS.md (ensure_defaults may leave
    one) does not count as a bot. AGENTS.md is created exclusively, so nothing is ever overwritten.
    """
    name = draft.parent.name
    if not NAME.fullmatch(name):
        raise BotError(f"{draft}: name must match {NAME.pattern}")
    if not draft.is_file():
        raise BotError(f"{draft}: no such draft")
    text = _read(draft)
    new = _parse(text, draft)
    d = settings.base_dir() / "bots" / name
    if (d / "AGENTS.md").is_file():
        raise BotError(f"{draft}: a bot named {name!r} already exists")
    for b in all():
        taken = sorted(set(b.owns) & set(new.owns))
        if taken:
            raise BotError(f"{draft}: {b.name} already owns {', '.join(taken)}")
    d.mkdir(parents=True, exist_ok=True)
    if not _create_if_absent(d / "AGENTS.md", text):
        raise BotError(f"{draft}: a bot named {name!r} already exists")
    (d / "memory").mkdir(exist_ok=True)
    _write(d / "CLAUDE.md", CLAUDE_MD)
    return load(name)
