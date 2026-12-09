"""Agent registry (agents.json), machine-local agent settings (~/.config/ageha/local.env), and the role router.

Harness code asks for a role ("implement", "review", "council", ...) and gets an agent; it never names a model.
Which model a local agent runs, where its server is and where its Claude Code config lives are machine-local
values in local.env, so swapping the local model is a config change, not a code change (docs/ARCHITECTURE.md).
"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REGISTRY = Path(os.environ.get("AGEHA_REGISTRY", ROOT / "agents.json"))


def local_env_path() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "ageha" / "local.env"


def local_env() -> dict[str, str]:
    """KEY=VALUE lines of local.env (comments and blank lines ignored); the process environment wins."""
    values: dict[str, str] = {}
    f = local_env_path()
    if f.is_file():
        for line in f.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                values[k.strip()] = os.path.expandvars(v.strip().strip('"').strip("'"))
    return {**values, **{k: v for k, v in os.environ.items() if k.startswith("AGEHA_LOCAL_")}}


@dataclass(frozen=True)
class Agent:
    name: str
    kind: str        # "local" | "cloud"
    runtime: str     # "claude-code" | "codex-cli" | "agy-cli"
    vendor: str
    roles: tuple[str, ...]
    cost: int
    covers: str
    command_name: str
    command_env: str = ""
    config_dir_env: str = ""

    def command(self) -> str:
        """The executable: the env override (tests use fakes), else PATH, else ~/.local/bin."""
        if self.command_env and os.environ.get(self.command_env):
            return os.environ[self.command_env]
        return shutil.which(self.command_name) or str(Path.home() / ".local/bin" / self.command_name)

    def config_dir(self) -> Path | None:
        """Claude Code config dir of a claude-code agent (where its transcripts are), if known."""
        if self.runtime != "claude-code":
            return None
        if self.config_dir_env:
            value = local_env().get(self.config_dir_env)
            return Path(value).expanduser() if value else None
        return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def load() -> dict[str, Agent]:
    data = json.loads(REGISTRY.read_text())["agents"]
    return {name: Agent(name, a["kind"], a.get("runtime", ""), a["vendor"], tuple(a["roles"]), int(a["cost"]),
                        a["covers"], a.get("command", name), a.get("command_env", ""), a.get("config_dir_env", ""))
            for name, a in data.items()}


def for_role(role: str, *, allow_cloud: bool = True, exclude: tuple[str, ...] = ()) -> list[Agent]:
    """Agents that can take `role`, cheapest first (stable by name), honouring the cloud switch."""
    agents = [a for a in load().values() if role in a.roles and a.name not in exclude
              and (allow_cloud or a.kind == "local")]
    return sorted(agents, key=lambda a: (a.cost, a.name))


def primary(role: str) -> Agent:
    """The agent that takes `role` in the pipeline (the cheapest one registered for it)."""
    agents = for_role(role)
    if not agents:
        raise SystemExit(f"ageha: no agent in {REGISTRY} has the role {role!r}")
    return agents[0]
