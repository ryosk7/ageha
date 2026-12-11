"""What the task records say about each model, and which profile values they argue for. Suggests, never writes.

models.json is a judge path (it decides who implements and who reviews), so a change goes through a reviewed
commit; this module only gathers the evidence. Records written before models had names in the pipeline can be
mapped in the overlay: {"history_names": {"old reviewer name": "model"}, "history_implementer": "model"}.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from . import registry, tunables
from .store import Task

      # findings before calibration is judged
        # reviews before output reliability is judged
         # tasks of one kind before a diff-size limit is moved
NOT_CONVERGED = ("not_fixed", "no_progress", "oscillation", "max_rounds")


@dataclass
class Observed:
    reviews: int = 0
    blocking: int = 0
    downgraded: int = 0          # blocking claims downgraded (no reproduction, out of spec, or no declared guarantee)
    unavailable: int = 0         # failed or schema-invalid reviews
    implemented: int = 0
    merged_diffs: list[int] = field(default_factory=list)       # diff lines of tasks merged within 2 rounds
    stuck_diffs: list[int] = field(default_factory=list)        # diff lines of tasks that did not converge
    stops: dict[str, int] = field(default_factory=lambda: defaultdict(int))


@dataclass(frozen=True)
class Suggestion:
    model: str
    trait: str
    current: object
    proposed: object
    evidence: str


def _diff_lines(t: Task) -> int | None:
    if not t.final_patch or not Path(t.final_patch).is_file():
        return None
    return sum(1 for ln in Path(t.final_patch).read_text(errors="replace").splitlines()
               if ln[:1] in "+-" and not ln.startswith(("+++", "---")))


def collect(tasks: list[Task], overlay: dict | None = None) -> dict[str, Observed]:
    overlay = registry.overlay() if overlay is None else overlay
    rename = overlay.get("history_names", {})
    legacy_impl = overlay.get("history_implementer", "")
    obs: dict[str, Observed] = defaultdict(Observed)
    for t in tasks:
        for rnd in t.rounds:
            review = rnd.get("review") or {}
            for name in review.get("reviewers", []):
                obs[rename.get(name, name)].reviews += 1
            for name in (review.get("unavailable") or {}):
                o = obs[rename.get(name, name)]
                o.reviews += 1
                o.unavailable += 1
            for f in review.get("findings", []):
                who = rename.get(f.get("reviewer", ""), f.get("reviewer", ""))
                # only findings made under the reproduction rule (they carry the field) say anything about calibration
                if who and "reproduction" in f and (f.get("severity") == "blocking" or f.get("downgraded")):
                    o = obs[who]
                    o.blocking += 1
                    o.downgraded += bool(f.get("downgraded"))
        impl = t.implementer or legacy_impl
        if not impl or not t.rounds:
            continue
        o = obs[impl]
        o.implemented += 1
        if t.stop_reason:
            o.stops[t.stop_reason] += 1
        lines = _diff_lines(t)
        if lines is None:
            continue
        if t.status.value == "merged" and len(t.rounds) <= 2:
            o.merged_diffs.append(lines)
        elif t.stop_reason in NOT_CONVERGED:
            o.stuck_diffs.append(lines)
    return dict(obs)


def suggest(models: dict[str, registry.Model], obs: dict[str, Observed]) -> list[Suggestion]:
    out = []
    for name, o in sorted(obs.items()):
        m = models.get(name)
        if m is None:
            continue
        if o.blocking >= tunables.value("calibration_min_blocking"):
            rate = o.downgraded / o.blocking
            want = 1 if rate >= 0.5 else 3 if rate <= 0.1 else 2
            if want != m.calibration:
                out.append(Suggestion(name, "calibration", m.calibration, want,
                                      f"{o.downgraded}/{o.blocking} blocking claims were downgraded (no reproduction, out of spec, or no declared guarantee)"))
        if o.reviews >= tunables.value("reliability_min_reviews") and o.unavailable / o.reviews >= 0.3 and m.structured > 1:
            out.append(Suggestion(name, "structured", m.structured, m.structured - 1,
                                  f"{o.unavailable}/{o.reviews} reviews failed or did not match the schema"))
        if o.stops.get("output_cap") and not m.thinking_runaway:
            out.append(Suggestion(name, "thinking_runaway", False, True,
                                  f"{o.stops['output_cap']} task(s) stopped at the output cap"))
        small_stuck = sorted(d for d in o.stuck_diffs if d < m.good_diff_lines)
        big_merged = sorted(d for d in o.merged_diffs if d > m.good_diff_lines)
        if len(small_stuck) >= tunables.value("diff_limit_min_tasks"):
            out.append(Suggestion(name, "good_diff_lines", m.good_diff_lines, small_stuck[len(small_stuck) // 2],
                                  f"{len(small_stuck)} tasks below the limit did not converge (sizes {small_stuck}); "
                                  "check that the cause was the model, not the spec or the harness"))
        elif len(big_merged) >= tunables.value("diff_limit_min_tasks"):
            out.append(Suggestion(name, "good_diff_lines", m.good_diff_lines, big_merged[0],
                                  f"{len(big_merged)} tasks above the limit merged within 2 rounds (sizes {big_merged})"))
    return out
