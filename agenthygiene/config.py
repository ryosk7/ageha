"""Typed view of ~/.config/agents/hygiene.json (overridable with AGENT_HYGIENE_CONFIG for tests)."""

from __future__ import annotations

import glob
import json
import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT = Path(__file__).resolve().parent.parent / "hygiene.json"


def _local() -> dict[str, str]:
    """Machine-local agent settings (local.env), so paths like $AGEHA_LOCAL_CONFIG_DIR/CLAUDE.md resolve."""
    try:
        import sys
        sys.path.insert(0, str(DEFAULT.parent))
        from agentkit import registry
        return registry.local_env()
    except Exception:
        return {}


def _expand_str(p: str, local: dict[str, str]) -> str:
    for k, v in local.items():
        p = p.replace(f"${k}", v).replace(f"${{{k}}}", v)
    return os.path.expanduser(p)


def expand(p: str) -> Path:
    return Path(_expand_str(p, _local()))


@dataclass(frozen=True)
class Config:
    entrypoints: dict[Path, int]
    memory_dirs: tuple[Path, ...]
    memory_index_budget: int
    memory_max_age_days: int
    commands: frozenset[str]
    subcommands: dict[str, frozenset[str]]
    retired: dict[str, str]
    runtime_prefixes: tuple[str, ...]
    deadline_horizon_days: int = 14
    budget_warn_ratio: float = 0.9
    review_checks: tuple[str, ...] = ()
    instruction_files: tuple[Path, ...] = ()


def load(path: Path | None = None) -> Config:
    path = path or Path(os.environ.get("AGENT_HYGIENE_CONFIG", DEFAULT))
    d = json.loads(path.read_text())
    local = _local()
    dirs: list[Path] = []
    for g in d["memory_globs"]:
        if "$" in _expand_str(g, local):
            continue  # a machine-local setting this machine does not have
        dirs += [Path(p) for p in sorted(glob.glob(_expand_str(g, local))) if Path(p).is_dir()]
    aliases = local.get("AGEHA_LOCAL_ALIASES", "").split()
    return Config(
        entrypoints={Path(_expand_str(k, local)): int(v) for k, v in d["entrypoints"].items()
                     if "$" not in _expand_str(k, local)},
        memory_dirs=tuple(dirs),
        memory_index_budget=int(d["memory_index_budget"]),
        memory_max_age_days=int(d["memory_max_age_days"]),
        commands=frozenset(d["commands"]) | frozenset(aliases),
        subcommands={k: frozenset(v) for k, v in d["subcommands"].items()},
        retired=dict(d["retired"]),
        runtime_prefixes=tuple(os.path.expanduser(p) for p in d["runtime_prefixes"]),
        deadline_horizon_days=int(d.get("deadline_horizon_days", 14)),
        budget_warn_ratio=float(d.get("budget_warn_ratio", 0.9)),
        review_checks=tuple(os.path.expanduser(c) for c in d.get("review_checks", [])),
        instruction_files=tuple(Path(p) for g in d.get("instruction_globs", [])
                                for p in sorted(glob.glob(os.path.expanduser(g)))),
    )
