"""Agent registry (agents.json) and the router that picks agents by role.

Exists so that which agent does what is data, not code scattered over modules: council members, extra reviewers
and the judge are chosen here, and each entry records the model weakness it covers (docs/ARCHITECTURE.md).
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REGISTRY = Path(os.environ.get("AGEHA_REGISTRY", ROOT / "agents.json"))


@dataclass(frozen=True)
class Agent:
    name: str
    kind: str        # "local" | "cloud"
    vendor: str
    roles: tuple[str, ...]
    cost: int
    covers: str


def load() -> dict[str, Agent]:
    data = json.loads(REGISTRY.read_text())["agents"]
    return {name: Agent(name, a["kind"], a["vendor"], tuple(a["roles"]), int(a["cost"]), a["covers"])
            for name, a in data.items()}


def for_role(role: str, *, allow_cloud: bool = True, exclude: tuple[str, ...] = ()) -> list[Agent]:
    """Agents that can take `role`, cheapest first (stable by name), honouring the cloud switch."""
    agents = [a for a in load().values() if role in a.roles and a.name not in exclude
              and (allow_cloud or a.kind == "local")]
    return sorted(agents, key=lambda a: (a.cost, a.name))
