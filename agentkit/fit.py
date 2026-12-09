"""From model traits to decisions: who takes which role, and how each call is set up. Pure functions.

Every rule names the trait it reads and why, so a new model needs a profile in models.json, never code.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from .registry import Model

# What a role needs at least. Reviewing and judging need schema-valid output and strong reasoning; an
# implementer needs to drive tools; a council member needs a usable independent answer.
NEEDS = {
    "implement": {"tool_use": 2},
    "contract": {"reasoning": 3, "structured": 2},
    "review": {"reasoning": 3, "structured": 2},
    "judge": {"reasoning": 3, "structured": 2},
    "propose": {"reasoning": 3, "structured": 2},
    "council": {"reasoning": 2, "structured": 2},
    "translate": {"structured": 2},
}


class NoModel(SystemExit):
    pass


def able(role: str, models: dict[str, Model], *, private: bool = False) -> list[Model]:
    """Models that meet the role's needs; private=True keeps only models whose data stays on this machine."""
    needs = NEEDS[role]
    return [m for m in models.values()
            if all(getattr(m, k) >= v for k, v in needs.items()) and (m.egress is False or not private)]


def _judging(m: Model) -> tuple:
    # strongest reasoning first, then the one least likely to block on non-defects, then reliable output, then cost
    return (-m.reasoning, -m.calibration, -m.structured, m.cost, m.name)


def implementer(models: dict[str, Model]) -> Model:
    """The cheapest model that drives tools well enough; among equals the better tool user.
    Cheap matters most here: the implementer runs every round, while review gates the result."""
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


def translator(models: dict[str, Model]) -> Model:
    """Interface text to the user's language: the cheapest model with reliable structured output, preferring
    one whose data stays on this machine (it runs in the background, often)."""
    cands = sorted(able("translate", models), key=lambda m: (m.egress, m.cost, -m.structured, m.name))
    if not cands:
        raise NoModel(f"ageha: no model can translate (needs {NEEDS['translate']})")
    return cands[0]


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
                        timeout_s=int(os.environ.get("AGENTKIT_AGENT_TIMEOUT") or 3600))


def parallel_attempts(model: Model, wanted: int) -> int:
    """Concurrent attempts beyond what the model serves at once only queue (ageha compete)."""
    return max(1, min(wanted, model.concurrency))


@dataclass(frozen=True)
class Team:
    implementer: Model
    contract: Model
    reviewer: Model


def team(models: dict[str, Model]) -> Team:
    """The pipeline's cast for one task. The reviewer avoids the implementer's family (shared blind spots)."""
    impl = implementer(models)
    return Team(impl, judge("contract", models), judge("review", models, avoid_family=impl.family))
