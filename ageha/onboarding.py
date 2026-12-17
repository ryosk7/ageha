"""The first-run questions and `ageha config`: the person's settings (agentkit/settings.py), asked once.

The first time `ageha` runs in a terminal for a person (stdin and stdout are terminals, not an agent), it asks for
the language agents write reports in, who commits the agents' work, an extra trailer line, how tasks merge by
default, and an optional notification command, and records that it asked. It never asks again; `ageha config`
asks the same questions with the current answers as defaults, and `--project` asks the per-project ones for the
repository at hand (kept on this machine, never in the repository).

  ageha config                     the questions again
  ageha config --project [-C DIR]  the questions that may differ per project, for that repository
  ageha config show [-C DIR]       every setting, its value and where it comes from
  ageha config set KEY VALUE [--project] [-C DIR]
  ageha config unset KEY [--project] [-C DIR]
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from agentkit import registry, settings

LANGUAGES = (("en", "English"), ("ja", "Japanese"), ("zh", "Chinese"), ("ko", "Korean"), ("es", "Spanish"),
             ("fr", "French"), ("de", "German"))
Ask = Callable[[str], str]


def needed(argv: list[str]) -> bool:
    """Whether to ask the first-run questions before running `argv`."""
    if argv and argv[0] in ("config", "-h", "--help", "help"):
        return False
    if os.environ.get("AGENT_TO_AGENT") == "1" or os.environ.get("AGEHA_ONBOARDING") == "0":
        return False
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return False
    try:
        return not settings.onboarded()
    except settings.SettingsError:
        return False  # `ageha config show` reports the broken file; the command itself goes on


def _git_identity() -> tuple[str, str]:
    def value(key: str) -> str:
        try:
            p = subprocess.run(["git", "config", "--global", key], capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return ""
        return p.stdout.strip()
    return value("user.name"), value("user.email")


def _choose(ask: Ask, out, question: str, options: list[tuple[str, str]], current: str) -> str:
    out(question)
    for i, (value, label) in enumerate(options, 1):
        out(f"  {i}) {label}" + ("  (current)" if value == current else ""))
    while True:
        answer = ask("Choose a number, or Enter to keep the current one: ").strip()
        if not answer:
            return current
        if answer.isdigit() and 1 <= int(answer) <= len(options):
            return options[int(answer) - 1][0]
        out("  Please type one of the numbers.")


def _text(ask: Ask, out, question: str, current: str, check: Callable[[str], object]) -> str:
    while True:
        answer = ask(f"{question} [{current or 'none'}]: ").strip()
        if not answer:
            return current
        if answer == "-":
            return ""
        try:
            check(answer)
            return answer
        except settings.SettingsError as e:
            out(f"  {e}")


def questions(ask: Ask, out, current: dict, per_project: bool = False) -> dict:
    """Ask, starting from `current` (the values in effect); returns the answers."""
    got: dict = {}
    if not per_project:
        lang = current["language"]
        options = list(LANGUAGES) + ([(lang, lang)] if lang not in dict(LANGUAGES) else []) + [("other", "Other")]
        got["language"] = _choose(ask, out, "Which language should agents write their reports to you in? "
                                  "(the screens stay English)", options, lang)
        if got["language"] == "other":
            got["language"] = _text(ask, out, "Language code (such as pt or vi)", "",
                                    lambda v: settings.check("language", v)) or lang
    name, email = current["commit_name"], current["commit_email"]
    git_name, git_email = _git_identity()
    out("")
    out("Commits are authored by the person and carry no co-author lines.")
    mode = _choose(ask, out, "Who is the author of the agents' commits?", [
        ("self", f"You: {name or git_name or '?'} <{email or git_email or '?'}>"),
        ("custom", "Another name and email"),
        ("repo", "Whatever each repository's git settings say (the agent's own identity if none)"),
    ], "self" if (name or git_name) and (email or git_email) else "repo")
    if mode == "self":
        got["commit_name"], got["commit_email"] = name or git_name, email or git_email
    elif mode == "custom":
        got["commit_name"] = _text(ask, out, "Name", name, lambda v: settings.check("commit_name", v))
        got["commit_email"] = _text(ask, out, "Email", email, lambda v: settings.check("commit_email", v))
    else:
        got["commit_name"], got["commit_email"] = "", ""
    out("")
    got["extra_trailer"] = _text(ask, out, "An optional extra trailer line in squash commits, such as "
                                 "'Reviewed-on: https://example.com/review/1' ('-' for none)",
                                 current["extra_trailer"], lambda v: settings.check("extra_trailer", v))
    out("")
    got["merge_mode"] = _choose(ask, out, "How should a finished task merge?", [
        ("auto", "Through a pull request when the repository is on GitHub, else into the local branch"),
        ("local", "Always into the local branch"),
        ("remote", "Always through a pull request")], current["merge_mode"])
    out("")
    argv = current["notify_command"]
    raw = _text(ask, out, "A command to notify you when a task needs you, as a JSON list with {title} and {body} "
                "('-' for none)", json.dumps(argv, ensure_ascii=False) if argv else "",
                lambda v: settings.check("notify_command", v))
    got["notify_command"] = settings.check("notify_command", raw) if raw else []
    return got


def effective(repo: Path | None) -> dict:
    return {name: settings.get(name, repo) for name in settings.KEYS}


def onboard(ask: Ask = input, out=print) -> None:
    out("Welcome to ageha. A few questions, asked once; change the answers any time with `ageha config`.")
    out("")
    answers = questions(ask, out, effective(None))
    settings.set_user(answers, onboarding_done=True)
    out("")
    out(f"Saved to {settings.user_file()}.")
    out("")


def _source(name: str, repo: Path | None) -> str:
    root = settings.project_root(repo) if repo else None
    if root and settings.KEYS[name].project and name in settings.project(root):
        return str(settings.project_file(root))
    if not settings.KEYS[name].project_only and name in settings.user():
        return str(settings.user_file())
    if name in settings.LEGACY and _legacy(name):
        return "models.local.json (older place)"
    return "default"


def _legacy(name: str) -> object:
    return registry.overlay().get(settings.LEGACY[name])


def _show_line(name: str, repo: Path, here: Path | None) -> str:
    if name == "roles":
        effective_roles = registry.roles(repo)
        val = json.dumps(effective_roles, ensure_ascii=False, sort_keys=True)
        if not effective_roles:
            return f"  roles = {val}   (default)"
        proj_roles = settings.project(here).get("roles") if here else None
        proj_keys = set(proj_roles) if isinstance(proj_roles, dict) else set()
        proj_path = str(settings.project_file(here)) if here else ""
        src = "; ".join(f"{r}: {proj_path if r in proj_keys else 'models.local.json'}" for r in sorted(effective_roles))
        return f"  roles = {val}   ({src})"
    if name == "disabled_models":
        val = json.dumps(settings.get(name, repo), ensure_ascii=False, sort_keys=True)
        return f"  disabled_models = {val}   ({_source(name, repo)})"
    return f"  {name} = {json.dumps(settings.get(name, repo), ensure_ascii=False)}   ({_source(name, repo)})"


def main(argv: list[str], ask: Ask = input, out=print) -> int:
    ap = argparse.ArgumentParser(prog="ageha config", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", nargs="?", choices=["show", "set", "unset"])
    ap.add_argument("key", nargs="?")
    ap.add_argument("value", nargs="?")
    ap.add_argument("--project", action="store_true", help="the setting of one repository (-C, default: here)")
    ap.add_argument("-C", dest="dir", type=Path, default=Path("."))
    a = ap.parse_args(argv)
    root = settings.project_root(a.dir) if a.project else None
    if a.project and root is None:
        out(f"ageha config: {a.dir.resolve()} is not in a git repository")
        return 2
    try:
        if a.action == "show":
            here = root or settings.project_root(a.dir)
            out(f"project: {here or '(not in a repository)'}")
            for name in settings.KEYS:
                out(_show_line(name, a.dir, here))
            return 0
        if a.action == "set":
            if not a.key or a.value is None:
                out("ageha config set KEY VALUE")
                return 2
            where = settings.set_project(root, {a.key: a.value}) if root else (settings.set_user({a.key: a.value})
                                                                                 or settings.user_file())
            out(f"{a.key} saved to {where}")
            return 0
        if a.action == "unset":
            if a.key not in settings.KEYS:
                out(f"ageha config: unknown setting {a.key!r}")
                return 2
            settings.unset(a.key, root)
            return 0
        if root:
            out(f"Settings for {root} (they override yours there; Enter keeps the value in effect).")
            settings.set_project(root, questions(ask, out, effective(a.dir), per_project=True))
            out(f"Saved to {settings.project_file(root)}.")
            return 0
        settings.set_user(questions(ask, out, effective(None)), onboarding_done=True)
        out(f"Saved to {settings.user_file()}.")
        return 0
    except settings.SettingsError as e:
        out(f"ageha config: {e}")
        return 2
    except (EOFError, KeyboardInterrupt):
        out("")
        out("ageha config: nothing saved")
        return 1
