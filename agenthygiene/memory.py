"""Memory freshness: every memory file carries `metadata.verified: YYYY-MM-DD`, the last day its content was
checked against reality. Missing or older than max_age_days = a review candidate. An optional
`metadata.review_by: YYYY-MM-DD` marks a known deadline (an expiring token, a feature end date); it is announced
from deadline_horizon_days before the date. Freshness never fails a
build (it depends on the calendar); it feeds the monthly review and the session-start notice."""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

FRONT = re.compile(r"\A---\n(.*?)\n---\n", re.S)


@dataclass(frozen=True)
class Memory:
    path: Path
    name: str
    verified: dt.date | None
    review_by: dt.date | None = None

    def age(self, today: dt.date) -> int | None:
        return (today - self.verified).days if self.verified else None


def parse(path: Path) -> Memory:
    m = FRONT.match(path.read_text(encoding="utf-8"))
    meta = (yaml.safe_load(m.group(1)) or {}) if m else {}
    md = meta.get("metadata") or {}
    return Memory(path, str(meta.get("name") or path.stem), _date(md.get("verified")), _date(md.get("review_by")))


def _date(v: object) -> dt.date | None:
    if isinstance(v, dt.date):
        return v
    if isinstance(v, str):
        try:
            return dt.date.fromisoformat(v)
        except ValueError:
            return None
    return None


def files(dirs: tuple[Path, ...]) -> list[Path]:
    return [p for d in dirs for p in sorted(d.glob("*.md")) if p.name != "MEMORY.md"]


def stale(dirs: tuple[Path, ...], max_age: int, today: dt.date) -> list[Memory]:
    out = []
    for p in files(dirs):
        mem = parse(p)
        if mem.verified is None or mem.age(today) > max_age:
            out.append(mem)
    return out


def due(dirs: tuple[Path, ...], horizon: int, today: dt.date) -> list[Memory]:
    """Memories whose review_by deadline is within `horizon` days (or already past)."""
    return [m for m in map(parse, files(dirs)) if m.review_by and (m.review_by - today).days <= horizon]


def touch(path: Path, today: dt.date) -> None:
    """Set metadata.verified to today, keeping the rest of the file byte-for-byte."""
    text = path.read_text(encoding="utf-8")
    m = FRONT.match(text)
    if not m:
        raise ValueError(f"{path}: no front matter")
    head = m.group(1)
    line = f"  verified: {today.isoformat()}"
    if re.search(r"^  verified: .*$", head, re.M):
        head = re.sub(r"^  verified: .*$", line, head, flags=re.M)
    elif re.search(r"^metadata:\s*$", head, re.M):
        head = re.sub(r"^metadata:\s*$", "metadata:\n" + line, head, count=1, flags=re.M)
    else:
        head += "\nmetadata:\n" + line
    path.write_text(f"---\n{head}\n---\n" + text[m.end():], encoding="utf-8")
