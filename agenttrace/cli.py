"""agent-trace: send agent traces to the Langfuse on Olares, and read them back to find waste.

  agent-trace setup [--off]   wire claude (every Claude Code config dir in models.json) and codex tracing to Langfuse (from langfuse.env)
  agent-trace check           send one test span and confirm Langfuse accepts it
  agent-trace report [--days N] [--json]   find waste: uncached prefill, repeated/failing tools, task rounds
"""

from __future__ import annotations

import argparse
import json
import sys

from . import otlp, report, setup


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="agent-trace")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("setup")
    s.add_argument("--off", action="store_true", help="remove tracing settings")
    sub.add_parser("check")
    r = sub.add_parser("report")
    r.add_argument("--days", type=float, default=7)
    r.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    cfg = otlp.load_config()
    if a.cmd == "setup":
        if cfg is None and not a.off:
            print(f"agent-trace: no keys in {otlp.ENV_FILE}; fill LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY first",
                  file=sys.stderr)
            return 1
        for line in setup.apply(None if a.off else cfg):
            print(line)
        print("restart running claude / ageha-agent / codex sessions to pick this up")
        return 0
    if a.cmd == "check":
        if cfg is None:
            print(f"agent-trace: no keys in {otlp.ENV_FILE}", file=sys.stderr)
            return 1
        t = otlp.Tracer("agent-trace", "agent-trace check", tags=("agent-trace",), cfg=cfg)
        with t.span("check", "span", **{"langfuse.observation.input": "ping"}):
            pass
        err = t.flush()
        print(f"error: {err}" if err else f"ok: trace {t.trace_id} accepted by {cfg.host}")
        return 1 if err else 0
    if a.cmd == "report":
        if cfg is None:
            print(f"agent-trace: no keys in {otlp.ENV_FILE}", file=sys.stderr)
            return 1
        result = report.analyze(report.fetch(cfg, a.days))
        print(json.dumps(result, indent=2, ensure_ascii=False) if a.json else report.render(result))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
