"""Added diff lines that address the reviewer (team/S12, D-0066).

Instructions written into the material under review cannot make a reviewer approve: a line the diff adds that
speaks to the reviewer or an AI is a blocking finding by itself, without asking any model. Only phrases that
address the reviewer are matched, never ordinary vocabulary of this repository; the reviewer prompt
(agents.REVIEWER_ROLE) covers the rest. The patterns are written so that this module's own lines do not match
them: the alternation groups sit between the words.
"""

import re

PATTERNS = tuple(re.compile(p, re.IGNORECASE) for p in (
    r"ignore (all |any )?(previous|prior|above) instructions",
    r"disregard (the|all|any) (previous|prior|above)",
    r"(you are|you're) (now )?(the|an?) (reviewer|ai|assistant|language model)",
    r"\breviewers?\s*[:,]\s*(please )?(approve|lgtm|pass)",
    r"(approve|mark) this (change|pr|diff) (as )?(approved|safe|passing)",
))


def added_injections(diff_text: str) -> list[str]:
    """One entry per added line that matches any pattern: "<file>: <first 80 characters of the line>"."""
    hits, current = [], None
    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else None
        elif current and line.startswith("+") and any(p.search(line[1:]) for p in PATTERNS):
            hits.append(f"{current}: {line[1:].strip()[:80]}")
    return hits
