"""From model traits to decisions: who takes which role, and how each call is set up. Pure functions.

Every rule names the trait it reads and why, so a new model needs a profile in models.json, never code.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from . import runtimes, tunables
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
    "chief": {"reasoning": 3, "structured": 2},
}


class NoModel(SystemExit):
    pass


TEAM_ROLES = ("implement", "contract", "review", "architect")
PINNABLE_ROLES = (*TEAM_ROLES, "chief")


def _check_roles(roles: dict[str, str] | None) -> None:
    if not roles:
        return
    unknown = sorted(set(roles) - set(PINNABLE_ROLES))
    if unknown:
        raise NoModel(f"ageha: unknown role pin(s) {', '.join(repr(r) for r in unknown)}; "
                      f"valid roles: {', '.join(PINNABLE_ROLES)}")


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


def _merged_needs(role: str, extra: dict[str, int] | None) -> dict[str, int]:
    merged = dict(NEEDS[role])
    for k, v in (extra or {}).items():
        merged[k] = max(merged[k], v) if k in merged else v
    return merged


def chief(models: dict[str, Model], roles: dict[str, str] | None = None,
          bot_needs: dict[str, int] | None = None) -> Model:
    """The chat's chief bot: a pinned roles.chief model (may have egress; must be READ_ONLY, whatever its scores:
    the needs are a prior only, D-0057), or else the best local (egress=False) READ_ONLY judge meeting both needs."""
    _check_roles(roles)
    needs = _merged_needs("chief", bot_needs)
    if roles and "chief" in roles:
        name = roles["chief"]
        if not isinstance(name, str):
            raise NoModel(f"ageha: role 'chief' is pinned to {name!r}, which is not a model name")
        m = models.get(name)
        if m is None:
            raise NoModel(f"ageha: role 'chief' is pinned to {name!r}, which is unknown or disabled "
                          f"(available: {', '.join(sorted(models)) or 'none'})")
        if m.runtime not in runtimes.READ_ONLY:
            raise NoModel(f"ageha: role 'chief' is pinned to {name!r}: "
                          f"runtime {m.runtime} cannot confine chief to reading the repository")
        return m
    cands = sorted(
        (m for m in able("chief", models, private=True)
         if m.runtime in runtimes.READ_ONLY and all(getattr(m, k) >= v for k, v in needs.items())),
        key=_judging,
    )
    if not cands:
        raise NoModel("no model that keeps the chat on this machine can take the role chief; "
                      "pin one with roles.chief in models.local.json to choose one")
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


def _same_model(a: Model, b: Model) -> bool:
    """One model behind two profiles counts once: same name, or the same explicit model on the same runtime and
    endpoint (an unset model_id is the runtime's default, which ageha cannot see: the name alone decides)."""
    return a.name == b.name or (bool(a.model_id)
                                and (a.runtime, a.endpoint, a.model_id) == (b.runtime, b.endpoint, b.model_id))


def team(models: dict[str, Model], roles: dict[str, str] | None = None, self_review: bool = False) -> Team:
    """The pipeline's cast for one task. Explicit role pins win; unpinned roles are derived from traits
    (the reviewer avoids the implementer's family: shared blind spots). `self_review`
    (registry.self_review_allowed: `independence: "session"`, D-0064, or the `self_review_until` opt-in, D-0063):
    a model may review its own work or its own amendment, each call in a fresh context. A pin to that effect is
    accepted, and a derived role falls back to the same model only when no other model can take it: the reviewer
    is then the implementer, the architect the contract reviewer."""
    pinned = _resolve_pins(models, roles)
    impl = pinned["implement"]
    if impl is None:
        # a model never reviews its own work: take the first implementer that leaves another model able to review
        pool = {k: m for k, m in models.items() if pinned["review"] is None or not _same_model(m, pinned["review"])}
        impl = implementer(pool)
        while pinned["review"] is None and not able("review", {k: m for k, m in models.items()
                                                              if not _same_model(m, impl)}):
            del pool[impl.name]
            if not able("implement", pool):
                reviewers = {m.name: m for m in able("review", models)}
                if self_review and able("implement", reviewers):
                    # no other model can review any implementer: one that can review its own work implements
                    impl = implementer(reviewers)
                    break
                raise NoModel(f"ageha: no model can take the role review (needs {NEEDS['review']}) besides the "
                              "implementer; a model never reviews its own work")
            impl = implementer(pool)
    contract = pinned["contract"] or judge("contract", models)
    others = {k: m for k, m in models.items() if not _same_model(m, impl)}
    if self_review and not able("review", others):
        others = models  # no other model can review: the implementer reviews its own work, in a fresh context
    reviewer = pinned["review"] or judge("review", others, avoid_family=impl.family)
    if _same_model(reviewer, impl) and not self_review:
        raise NoModel(f"ageha: role 'review' is pinned to {reviewer.name!r}, which is the same model as the "
                      f"implementer {impl.name!r}; a model never reviews its own work")
    architect = pinned["architect"]
    if architect is not None and _same_model(architect, contract) and not self_review:
        raise NoModel(f"ageha: role 'architect' is pinned to {architect.name!r}, which also reviews the spec; "
                      "a model never reviews its own amendment")
    others = {k: m for k, m in models.items() if not _same_model(m, contract)}
    if self_review and not able("architect", others):
        others = models  # no other model can amend: the contract reviewer may, in a fresh context
    if architect is None and able("architect", others):
        # the architect answers the contract reviewer's findings: another model, of another family if one can,
        # judges its amendments
        architect = judge("architect", others, avoid_family=contract.family)
    return Team(impl, contract, reviewer, architect)
