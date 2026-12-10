"""Interface text: English, written where it is shown.

    say("No tasks are running.")
    say("Round {n}: {verdict}", n=2, verdict=v)

The screens and messages of the harness are English only (decided 2026-12-10: model-made translations kept on each
machine were unreviewed and drifted, e.g. "pane" rendered as "bread"). say() only fills a template with named
values; call sites may as well be plain strings, and new code need not use it.

The person's language (language(): AGEHA_LANG, else their setting, agentkit/settings.py) is for what agents write
for them to read, such as reports and answers; it is put in those prompts, never used to translate the interface.
tests/test_text.py keeps Japanese out of code.
"""

from __future__ import annotations

import os

SOURCE = "en"


def language() -> str:
    """The language the person reads agents' reports in."""
    if os.environ.get("AGEHA_LANG"):
        return os.environ["AGEHA_LANG"]
    from . import settings
    try:
        return str(settings.get("language") or SOURCE)
    except settings.SettingsError:
        return SOURCE  # an unreadable settings file must not break every report; `ageha config` names it


def say(template: str, /, **values: object) -> str:
    return template.format(**values) if values else template
