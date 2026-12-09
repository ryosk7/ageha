"""Stale-reference check: do the paths and commands an instruction or memory file mentions still exist?

Only references inside code spans (`...`) and fenced blocks are checked, since that is how instructions
name paths and commands. Deliberately conservative, to avoid false alarms:
  * paths: only host paths (~/..., /home/...); other absolute paths (container paths, URL paths) are skipped,
    as are placeholders (<id>, *, $VAR, {x}) and runtime state that may not exist yet (runtime_prefixes)
  * commands: only names listed in config.commands (plus subcommands where declared)
  * retired names: any mention of a name in config.retired is stale (renames become a check, not a memory)
"""

from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from .config import Config

INLINE = re.compile(r"`([^`\n]+)`")
FENCE = re.compile(r"```[^\n]*\n(.*?)```", re.S)
PLACEHOLDER = re.compile(r"[<>*{}$]")
TRAILING = ".,;:)]'\"\u3001\u3002\uff09"  # also the Japanese comma, full stop and closing paren


@dataclass(frozen=True)
class Issue:
    file: Path
    kind: str  # path | command | subcommand | retired
    ref: str
    detail: str

    def __str__(self) -> str:
        return f"{self.file}: {self.kind} `{self.ref}` {self.detail}"


def snippets(text: str) -> list[str]:
    out = []
    for block in FENCE.findall(text):
        out += [line for line in block.splitlines() if line.strip()]
    out += INLINE.findall(FENCE.sub(" ", text))
    return out


def check_text(file: Path, text: str, cfg: Config) -> list[Issue]:
    issues: list[Issue] = []
    for name, why in cfg.retired.items():
        if re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", text):
            issues.append(Issue(file, "retired", name, f"is retired: {why}"))
    for snip in snippets(text):
        tokens = snip.split()
        for tok in tokens:
            tok = tok.rstrip(TRAILING).lstrip("('\"")
            if not (tok.startswith("~/") or tok.startswith("/home/")) or PLACEHOLDER.search(tok):
                continue
            p = os.path.expanduser(tok)
            if not os.path.exists(p) and not any(p.startswith(r) for r in cfg.runtime_prefixes):
                issues.append(Issue(file, "path", tok, "does not exist"))
        if not tokens:
            continue
        first = tokens[1] if tokens[0].endswith("=1") and len(tokens) > 1 else tokens[0]  # `ENV=1 cmd ...`
        idx = tokens.index(first)
        if first in cfg.commands and shutil.which(first) is None:
            issues.append(Issue(file, "command", first, "is not on PATH"))
        subs = cfg.subcommands.get(first)
        if subs and len(tokens) > idx + 1:
            sub = tokens[idx + 1]
            if re.fullmatch(r"[a-z][a-z-]*", sub) and sub not in subs:
                issues.append(Issue(file, "subcommand", f"{first} {sub}", f"is not one of {sorted(subs)}"))
    return list(dict.fromkeys(issues))


def check_files(files: list[Path], cfg: Config) -> list[Issue]:
    issues = []
    for f in files:
        if f.is_file():
            issues += check_text(f, f.read_text(encoding="utf-8", errors="replace"), cfg)
    return issues
