"""Accepted specs, pinned by content hash: a spec that passed contract review once is not reviewed again.

Exists because contract review is not repeatable: on 2026-12-09 the byte-identical spec passed twice and was
rejected once with 10 issues. Any change to the spec text changes the hash and gets a fresh review.
The store is a convenience: when it is missing or unreadable the review simply runs.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from . import store


def path() -> Path:
    return store.ROOT / "contract-accepted.json"


def digest(spec_raw: str) -> str:
    return hashlib.sha256(spec_raw.encode("utf-8")).hexdigest()


def _read() -> dict[str, str]:
    try:
        d = json.loads(path().read_text())
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in d.items() if isinstance(k, str) and isinstance(v, str)} if isinstance(d, dict) else {}


def lookup(spec_raw: str) -> str | None:
    """The id of the task whose contract review accepted this exact spec, if any."""
    return _read().get(digest(spec_raw))


def record(spec_raw: str, task_id: str) -> None:
    d = _read()
    d.setdefault(digest(spec_raw), task_id)
    store.ROOT.mkdir(parents=True, exist_ok=True)
    tmp = path().with_suffix(f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(d, indent=1))
    os.replace(tmp, path())
