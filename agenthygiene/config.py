"""Typed view of ~/.config/agents/hygiene.json (overridable with AGENT_HYGIENE_CONFIG for tests)."""

from __future__ import annotations

import glob
import json
import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT = Path(__file__).resolve().parent.parent / "hygiene.json"


def expand(p: str) -> Path:
    return Path(os.path.expanduser(p))


def model_config_dirs() -> list[Path]:
    """Dedicated Claude Code config dirs of the models in models.json (their CLAUDE.md and memory count too)."""
    try:
        import sys
        sys.path.insert(0, str(DEFAULT.parent))
        from agentkit import registry
        return sorted({m.dedicated_config_dir() for m in registry.load().values() if m.dedicated_config_dir()})
    except Exception:
        return []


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
    extra_dirs = model_config_dirs()
    dirs: list[Path] = []
    for g in [*d["memory_globs"], *(str(c / "projects/*/memory") for c in extra_dirs)]:
        dirs += [Path(p) for p in sorted(glob.glob(os.path.expanduser(g))) if Path(p).is_dir()]
    entrypoints = {expand(k): int(v) for k, v in d["entrypoints"].items()}
    for c in extra_dirs:
        entrypoints.setdefault(c / "CLAUDE.md", int(d.get("model_entrypoint_budget", 2400)))
    try:
        from agentkit import registry
        aliases = set(registry.aliases())
    except Exception:
        aliases = set()
    return Config(
        entrypoints=entrypoints,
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
