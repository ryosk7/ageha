"""ageha optimize: weekly harness metrics and a Japanese report.

  ageha optimize run [--days N] [--dry-run]   collect, compare with last run, write a report (and announce it)
  ageha optimize pending                      print the unacknowledged report, if any
  ageha optimize ack                          stop announcing it
Exit codes: 0 ok / no trace data / another run holds the lock, 1 error (an error report is still written).
"""

from __future__ import annotations

import argparse
import sys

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
    a = ap.parse_args(argv)
    if a.cmd == "run":
        res = core.run(a.days, a.dry_run)
        if res.outcome == "locked":
            print("別の agent-optimize が実行中なので、何もせずに終わります。")
            return 0
        print(f"レポート: {res.report}")
        if res.error:
            print(f"エラー: {res.error}", file=sys.stderr)
        return 1 if res.outcome == "error" else 0
    if a.cmd == "pending":
        p = core.pending()
        if p:
            print(p)
        return 0
    print("確認済みにしました。" if core.ack() else "未確認のレポートはありません。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
