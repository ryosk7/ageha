"""From model traits to decisions: who takes which role, and how each call is set up. Pure functions.

Every rule names the trait it reads and why, so a new model needs a profile in models.json, never code.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from . import tunables
from .registry import Model

# What a role needs at least. Reviewing and judging need schema-valid output and strong reasoning; an
# implementer needs to drive tools; a council member needs a usable independent answer.
NEEDS = {
    "implement": {"tool_use": 2},
    "contract": {"reasoning": 3, "structured": 2},
    "architect": {"reasoning": 3, "structured": 2},
    "review": {"reasoning": 3, "structured": 2},
    "judge": {"reasoning": 3, "structured": 2},
    "propose": {"reasoning": 3, "structured": 2},
    "council": {"reasoning": 2, "structured": 2},
}


class NoModel(SystemExit):
    pass


TEAM_ROLES = ("implement", "contract", "review", "architect")


def _check_roles(roles: dict[str, str] | None) -> None:
    if not roles:
        return
    unknown = sorted(set(roles) - set(TEAM_ROLES))
    if unknown:
        raise NoModel(f"ageha: unknown role pin(s) {', '.join(repr(r) for r in unknown)}; "
                      f"valid roles: {', '.join(TEAM_ROLES)}")


def _pinned(role: str, models: dict[str, Model], roles: dict[str, str] | None) -> Model | None:
    if not roles or role not in roles:
        return None
    name = roles[role]
    if not isinstance(name, str):
        raise NoModel(f"ageha: role {role!r} is pinned to {name!r}, which is not a model name")
    m = models.get(name)
    if m is None:
        raise NoModel(f"ageha: role {role!r} is pinned to {name!r}, which is unknown or disabled "
                      f"(available: {', '.join(sorted(models)) or 'none'})")
    missing = {k: (getattr(m, k), v) for k, v in NEEDS[role].items() if getattr(m, k) < v}
    if missing:
        why = ", ".join(f"{k}={got} < {need}" for k, (got, need) in missing.items())
        raise NoModel(f"ageha: role {role!r} is pinned to {name!r}, which does not meet its needs ({why})")
    return m


def _resolve_pins(models: dict[str, Model], roles: dict[str, str] | None) -> dict[str, Model | None]:
    _check_roles(roles)
    return {role: _pinned(role, models, roles) for role in TEAM_ROLES}


def able(role: str, models: dict[str, Model], *, private: bool = False) -> list[Model]:
    """Models that meet the role's needs; private=True keeps only models whose data stays on this machine."""
    needs = NEEDS[role]
    return [m for m in models.values()
            if all(getattr(m, k) >= v for k, v in needs.items()) and (m.egress is False or not private)]


def _judging(m: Model) -> tuple:
    # strongest reasoning first, then the one least likely to block on non-defects, then reliable output, then cost
    return (-m.reasoning, -m.calibration, -m.structured, m.cost, m.name)


def implementer(models: dict[str, Model], roles: dict[str, str] | None = None) -> Model:
    """The pinned implementer if given, else the cheapest model that drives tools well enough; among equals the better
    tool user. Cheap matters most here: the implementer runs every round, while review gates the result.
    Any explicit role pin in `roles` is validated even when only the implementer is needed."""
    pinned = _resolve_pins(models, roles)
    if pinned["implement"] is not None:
        return pinned["implement"]
    cands = sorted(able("implement", models), key=lambda m: (m.cost, -m.tool_use, -m.reasoning, m.name))
    if not cands:
        raise NoModel("ageha: no model can implement (needs tool_use >= 2)")
    return cands[0]


def judge(role: str, models: dict[str, Model], *, avoid_family: str = "") -> Model:
    """contract / review / judge / propose: the best judge, preferring a family other than `avoid_family`
    (a reviewer of the implementer's own family shares its blind spots)."""
    cands = sorted(able(role, models), key=lambda m: (m.family == avoid_family, *_judging(m)))
    if not cands:
        raise NoModel(f"ageha: no model can take the role {role} (needs {NEEDS[role]})")
    return cands[0]


def second_opinions(models: dict[str, Model], primary: Model, implementer_: Model) -> list[Model]:
    """Extra reviewers for risky changes: one per family not already represented, best judge of each."""
    seen, out = {primary.family, implementer_.family}, []
    for m in sorted(able("review", models), key=_judging):
        if m.family not in seen:
            seen.add(m.family)
            out.append(m)
    return out


def council(models: dict[str, Model], *, private: bool = False) -> list[Model]:
    """Independent answers need independent models: the best of every family that can answer."""
    best: dict[str, Model] = {}
    for m in sorted(able("council", models, private=private), key=_judging):
        best.setdefault(m.family, m)
    return list(best.values())


@dataclass(frozen=True)
class CallSettings:
    thinking_budget: int   # 0 = leave the model's thinking alone
    diff_limit: int        # the diff size the implementer is told to stay within (0 = none)
    timeout_s: int


def settings(model: Model, role: str) -> CallSettings:
    """thinking_runaway: cap thinking at a quarter of the output cap, so three quarters stay for tool calls.
    good_diff_lines: the implementer is told its reliable size, and to stop and ask for a split beyond it."""
    budget = model.max_output_tokens // 4 if model.thinking_runaway else 0
    return CallSettings(thinking_budget=budget, diff_limit=model.good_diff_lines if role == "implement" else 0,
                        timeout_s=agent_timeout_s())


def agent_timeout_s() -> int:
    """How long one agent call may run: AGENTKIT_AGENT_TIMEOUT when set, else the agent_timeout_s tunable."""
    return int(os.environ.get("AGENTKIT_AGENT_TIMEOUT") or tunables.value("agent_timeout_s"))


def parallel_attempts(model: Model, wanted: int) -> int:
    """Concurrent attempts beyond what the model serves at once only queue (ageha compete)."""
    return max(1, min(wanted, model.concurrency))


@dataclass
class Team:  # mutable: a task re-casts a role in place when its model becomes unavailable (lifecycle/S5)
    implementer: Model
    contract: Model
    reviewer: Model
    architect: Model | None = None  # amends the spec inside the task (lifecycle/S1); None: no model can


def team(models: dict[str, Model], roles: dict[str, str] | None = None) -> Team:
    """The pipeline's cast for one task. Explicit role pins win; unpinned roles are derived from traits
    (the reviewer avoids the implementer's family: shared blind spots)."""
    pinned = _resolve_pins(models, roles)
    impl = pinned["implement"] or implementer(models)
    contract = pinned["contract"] or judge("contract", models)
    reviewer = pinned["review"] or judge("review", models, avoid_family=impl.family)
    architect = pinned["architect"]
    if architect is not None and architect.name == contract.name:
        raise NoModel(f"ageha: role 'architect' is pinned to {architect.name!r}, which also reviews the spec; "
                      "a model never reviews its own amendment")
    others = {k: m for k, m in models.items() if k != contract.name}
    if architect is None and able("architect", others):
        # the architect answers the contract reviewer's findings: another model, of another family if one can,
        # judges its amendments
        architect = judge("architect", others, avoid_family=contract.family)
    return Team(impl, contract, reviewer, architect)
