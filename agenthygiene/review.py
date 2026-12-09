"""Monthly review: deterministic findings + an LLM-drafted proposal per stale memory. A human decides.

The reviewer agent is read-only by construction (no Edit/Write tools); it checks each memory against the
machine's current state and proposes keep / update / delete. The report is written to the state dir and
flagged as pending; the session-start notice shows it until `agent-hygiene ack`.
"""

from __future__ import annotations

import datetime as dt
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from agentkit.text import msg

STATE = Path(os.environ.get("AGENT_HYGIENE_STATE_DIR")
             or Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "agent-hygiene")
PENDING = STATE / "pending"
CLAUDE = os.environ.get("AGENT_HYGIENE_CLAUDE", "claude")
MODEL = os.environ.get("AGENT_HYGIENE_MODEL")
TIMEOUT_S = 1800

# The reviewer prompt is hygiene.review.prompt in the message catalog (agentkit/text.py).



@dataclass(frozen=True)
class CheckResult:
    command: str
    ok: bool
    output: str

    def __str__(self) -> str:
        return f"check `{self.command}`: {'OK' if self.ok else 'FAILED'} {self.output[-300:].strip()}"


def run_checks(commands: tuple[str, ...]) -> list[CheckResult]:
    """Configured drift checks (e.g. the Olares container copy). Run only in review: they may need the network."""
    out = []
    for c in commands:
        try:
            p = subprocess.run(c, shell=True, capture_output=True, text=True, timeout=120)
            out.append(CheckResult(c, p.returncode == 0, p.stdout + p.stderr))
        except subprocess.TimeoutExpired:
            out.append(CheckResult(c, False, "timed out after 120s"))
    return out


def write_report(targets: list[Path], findings: list[str], today: dt.date) -> Path:
    STATE.mkdir(parents=True, exist_ok=True)
    report = STATE / f"review-{today.isoformat()}.md"
    none = "- " + msg("hygiene.review.none")
    prompt = msg("hygiene.review.prompt", targets="\n".join(f"- {t}" for t in targets) or none,
                 findings="\n".join(f"- {f}" for f in findings) or none)
    cmd = [CLAUDE, "-p", "--output-format", "text", "--strict-mcp-config", "--tools", "Bash,Read,Grep,Glob",
           "--allowedTools", "Bash,Read,Grep,Glob", "--disallowedTools", "Edit,Write,MultiEdit,NotebookEdit"]
    if MODEL:
        cmd += ["--model", MODEL]
    p = subprocess.run(cmd, input=prompt, capture_output=True, text=True, cwd=STATE, timeout=TIMEOUT_S)
    if p.returncode != 0 or not p.stdout.strip():
        raise RuntimeError(f"review agent failed (exit {p.returncode}): {p.stderr.strip()[:500]}")
    header = msg("hygiene.review.header", date=today.isoformat())
    report.write_text(header + p.stdout.strip() + "\n", encoding="utf-8")
    PENDING.write_text(str(report))
    return report


def pending_report() -> Path | None:
    if PENDING.is_file():
        p = Path(PENDING.read_text().strip())
        return p if p.is_file() else None
    return None


def ack() -> None:
    PENDING.unlink(missing_ok=True)
