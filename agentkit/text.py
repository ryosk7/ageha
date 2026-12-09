"""User-facing text: kept in messages/<lang>.toml, never in code.

Code names a message by key and passes values: msg("status.running"), msg("compete.round", n=2). The language is
AGEHA_LANG (default ja). Keys are the TOML tables joined with dots. Values are str.format templates, so a literal
brace is written {{ or }}. tests/test_text.py keeps code free of Japanese, every key used in code defined and every
defined key used.
"""

from __future__ import annotations

import os
import tomllib
from functools import cache
from pathlib import Path

DIR = Path(__file__).resolve().parent.parent / "messages"
DEFAULT_LANG = "ja"


def lang() -> str:
    return os.environ.get("AGEHA_LANG") or DEFAULT_LANG


def _flatten(table: dict, prefix: str = "") -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in table.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            out.update(_flatten(v, key + "."))
        else:
            out[key] = v
    return out


@cache
def catalog(language: str) -> dict[str, str]:
    return _flatten(tomllib.loads((DIR / f"{language}.toml").read_text(encoding="utf-8")))


def msg(key: str, **values: object) -> str:
    template = catalog(lang())[key]
    return template.format(**values) if values else template
