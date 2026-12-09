"""Instruction budget: bytes an agent loads into every session, which instruction files tend to only grow.

Bytes, not tokens: deterministic and offline. (UTF-8 Japanese is ~3 bytes per character.)
Imports are lines of the form `@path` (Claude Code CLAUDE.md imports), resolved recursively.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

MAX_DEPTH = 5


@dataclass(frozen=True)
class Load:
    entry: Path
    files: tuple[Path, ...]
    total: int
    budget: int
    missing: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return self.total <= self.budget and not self.missing


def resolve(entry: Path) -> tuple[list[Path], list[str]]:
    seen: list[Path] = []
    missing: list[str] = []

    def walk(f: Path, depth: int) -> None:
        if f in seen or depth > MAX_DEPTH:
            return
        if not f.is_file():
            missing.append(str(f))
            return
        seen.append(f)
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if s.startswith("@") and len(s) > 1 and " " not in s:
                target = Path(os.path.expanduser(s[1:]))
                walk(target if target.is_absolute() else f.parent / target, depth + 1)

    walk(entry, 0)
    return seen, missing


def measure(entry: Path, budget: int) -> Load:
    files, missing = resolve(entry)
    return Load(entry, tuple(files), sum(f.stat().st_size for f in files), budget, tuple(missing))
