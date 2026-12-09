"""ageha optimize: weekly harness metrics and a report for people.

  ageha optimize run [--days N] [--dry-run]   collect, compare with last run, write a report (and announce it)
  ageha optimize pending                      print the unacknowledged report, if any
  ageha optimize ack                          stop announcing it
  ageha optimize propose [--report R]         turn a report into harness-change specs (nothing runs by itself)
Exit codes: 0 ok / no trace data / another run holds the lock, 1 error (an error report is still written).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from agentkit.text import msg

from . import core


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="ageha optimize", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--days", type=float, default=7)
    r.add_argument("--dry-run", action="store_true")
    sub.add_parser("pending")
    sub.add_parser("ack")
    pr = sub.add_parser("propose")
    pr.add_argument("--report", type=Path)
    a = ap.parse_args(argv)
    if a.cmd == "run":
        res = core.run(a.days, a.dry_run)
        if res.outcome == "locked":
            print(msg("optimize.cli.locked"))
            return 0
        print(msg("optimize.cli.report", path=res.report))
        if res.error:
            print(msg("optimize.cli.error", error=res.error), file=sys.stderr)
        return 1 if res.outcome == "error" else 0
    if a.cmd == "propose":
        from . import propose
        written, rejected = propose.propose(a.report)
        for r in rejected:
            print(msg("optimize.cli.rejected", reason=r))
        if not written:
            print(msg("optimize.cli.no_proposals"))
            return 0
        print(msg("optimize.cli.proposals_written"))
        for f in written:
            print(f"  ageha run -C {propose.REPO} {f}")
        return 0
    if a.cmd == "pending":
        p = core.pending()
        if p:
            print(p)
        return 0
    print(msg("optimize.cli.acked") if core.ack() else msg("optimize.cli.nothing_to_ack"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
