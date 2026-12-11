"""The human check, one predicate for every screen that offers approval.

Approval is for a person at a terminal, never for an agent: agents run without a TTY (a bare
subprocess) or inside Claude Code, where the CLAUDECODE environment variable is present at all,
even when empty. Present-but-empty counts as an agent; that is deliberately stricter than
`not os.environ.get("CLAUDECODE")`, which treated an empty value as a human.
"""

from __future__ import annotations

import os
import sys

#: Where a human may approve from. "chat" is reserved for the chat screen; today only "terminal" exists.
CHANNELS = ("terminal", "chat")


def human_terminal() -> bool:
    """A person at a terminal: stdin and stdout are TTYs, and this is not running inside Claude Code."""
    return sys.stdin.isatty() and sys.stdout.isatty() and "CLAUDECODE" not in os.environ


class NotHuman(RuntimeError):
    """An approval was attempted from a process that is not a person at a terminal."""
