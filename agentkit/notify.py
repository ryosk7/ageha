"""Tell the person when a task needs them (waiting for approval, stopped, failed), wherever they are.

Two channels, both best effort (a failed notification never changes a task):
  * the terminal the pipeline runs in (its Rex tab): an OSC 9 desktop notification and a bell;
  * the notify_command setting (agentkit/settings.py, per project or overall; `ageha config`), an argv list whose
    items may hold {title} and {body}, e.g. ["curl", "-s", "-d", "{body}", "-H", "Title: {title}",
    "https://ntfy.example/ageha"] to reach a phone. Kept on this machine because it names this person's endpoint.
Why: needs_human waited unseen until someone looked (2026-12-10 survey: Jules, Copilot, Conductor all notify).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

TIMEOUT_S = 15


def _terminal(title: str, body: str) -> None:
    """Only when the pipeline's own output is a terminal (its Rex tab), never a pipe (tests, a waiting caller)."""
    if not sys.stdout.isatty():
        return
    clean = f"{title}: {body}".replace("\x1b", "").replace("\x07", "")[:300]
    sys.stdout.write(f"\x1b]9;{clean}\x07\a")
    sys.stdout.flush()


def _command(argv: list[str], title: str, body: str) -> None:
    try:
        subprocess.run([a.replace("{title}", title).replace("{body}", body) for a in argv], timeout=TIMEOUT_S,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"ageha: notification failed: {e}", file=sys.stderr)


def send(title: str, body: str, repo: Path | None = None) -> None:
    if os.environ.get("AGEHA_NOTIFY") == "0":
        return
    from . import settings
    _terminal(title, body)
    try:
        argv = settings.get("notify_command", repo)
    except settings.SettingsError as e:
        print(f"ageha: notification command not read: {e}", file=sys.stderr)
        return
    if isinstance(argv, list) and argv and all(isinstance(a, str) for a in argv):
        _command(argv, title, body)
