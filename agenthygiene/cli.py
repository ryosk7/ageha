"""agent-hygiene: keep agent instructions and memory fresh and lean.

  agent-hygiene check            stale references + instruction budgets + memory freshness (exit 1 on
                                 stale references or budget overrun; old memories are only listed)
  agent-hygiene review           check, then draft a review report with an LLM (monthly timer runs this)
  agent-hygiene touch FILE...    mark memory files as verified today
  agent-hygiene ack              mark the pending review report as handled
"""

from __future__ import annotations

import argparse
import datetime as dt
import sys
from dataclasses import dataclass
from pathlib import Path

from . import budget, config, memory, refs, review


@dataclass
class Findings:
    ref_issues: list[refs.Issue]
    loads: list[budget.Load]
    index_over: list[tuple[Path, int]]
    stale_memories: list[memory.Memory]
    due_memories: list[memory.Memory]
    warn_ratio: float = 0.9

    @property
    def warned(self) -> bool:
        """Within budget but above warn_ratio: not a failure, but worth a monthly slimming proposal."""
        return any(ld.ok and ld.total > ld.budget * self.warn_ratio for ld in self.loads)

    @property
    def failing(self) -> bool:
        return bool(self.ref_issues or self.index_over or any(not ld.ok for ld in self.loads))

    def lines(self, today: dt.date) -> list[str]:
        out = [str(i) for i in self.ref_issues]
        for ld in self.loads:
            state = "OK" if ld.ok else "OVER BUDGET" if not ld.missing else f"missing import {list(ld.missing)}"
            if ld.ok and ld.total > ld.budget * self.warn_ratio:
                state = f"WARN {ld.total / ld.budget:.0%} of budget"
            out.append(f"instructions {ld.entry}: {ld.total} / {ld.budget} bytes ({len(ld.files)} files) {state}")
        out += [f"memory index {p}: {n} bytes > budget" for p, n in self.index_over]
        for m in self.due_memories:
            days = (m.review_by - today).days
            when = f"in {days} days" if days >= 0 else f"{-days} days overdue"
            out.append(f"memory deadline {m.review_by} ({when}): {m.path}")
        for m in self.stale_memories:
            age = f"{m.age(today)} days old" if m.verified else "never verified"
            out.append(f"memory needs review ({age}): {m.path}")
        return out


def collect(cfg: config.Config, today: dt.date) -> Findings:
    loads = [budget.measure(e, b) for e, b in cfg.entrypoints.items() if e.exists()]
    instruction_files = list(dict.fromkeys([f for ld in loads for f in ld.files] + list(cfg.instruction_files)))
    mem_files = memory.files(cfg.memory_dirs)
    index_over = []
    for d in cfg.memory_dirs:
        idx = d / "MEMORY.md"
        if idx.is_file() and idx.stat().st_size > cfg.memory_index_budget:
            index_over.append((idx, idx.stat().st_size))
    return Findings(
        ref_issues=refs.check_files(instruction_files + mem_files + [d / "MEMORY.md" for d in cfg.memory_dirs], cfg),
        loads=loads, index_over=index_over,
        stale_memories=memory.stale(cfg.memory_dirs, cfg.memory_max_age_days, today),
        due_memories=memory.due(cfg.memory_dirs, cfg.deadline_horizon_days, today),
        warn_ratio=cfg.budget_warn_ratio)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="agent-hygiene", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check")
    sub.add_parser("review")
    sub.add_parser("touch").add_argument("files", nargs="+", type=Path)
    sub.add_parser("ack")
    a = ap.parse_args(argv)
    today = dt.date.today()
    cfg = config.load()

    if a.cmd == "touch":
        for f in a.files:
            memory.touch(f, today)
            print(f"verified {today}: {f}")
        return 0
    if a.cmd == "ack":
        review.ack()
        print("review acknowledged")
        return 0

    f = collect(cfg, today)
    for line in f.lines(today):
        print(line)
    if a.cmd == "check":
        return 1 if f.failing else 0

    external = review.run_checks(cfg.review_checks)
    targets = list(dict.fromkeys(m.path for m in f.stale_memories + f.due_memories))
    problems = [c for c in external if not c.ok]
    if not targets and not f.failing and not f.warned and not problems:
        print("nothing to review")
        return 0
    findings = [ln for ln in f.lines(today) if "needs review" not in ln] + [str(c) for c in external]
    report = review.write_report(targets, findings, today)
    print(f"report: {report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
