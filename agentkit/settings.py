"""The person's own settings: language, who commits, notifications, how a task merges. Asked once by the onboarding
(`ageha` in a terminal, the first time: ageha/onboarding.py), changed any time with `ageha config`.

Layers, the first that has the key wins:
  1. the project's settings (per repository, kept on this machine only: ~/.config/ageha/projects/<name>.json)
  2. the person's settings (~/.config/ageha/settings.json)
  3. older places these keys lived (language, squash_trailer, notify_command in models.local.json), read only
  4. the defaults below

Nothing here decides a verdict (that is agentkit.json and .agent-policy.json, reviewed by a person), and no
project file sits in a repository, so a name or an email never ends up in a public one.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import registry, tunables


@dataclass(frozen=True)
class Key:
    name: str
    default: object
    project: bool   # may differ per project
    kind: str       # "text" | "choice" | "argv" | "count"
    choices: tuple[str, ...] = ()


TUNABLE = object()  # the default is the tunable of the same name, read when the setting is (agentkit/tunables.py)

KEYS = {k.name: k for k in (
    Key("language", "en", False, "text"),
    Key("commit_name", "", True, "text"),     # empty: the repository's git user, else the agent's own identity
    Key("commit_email", "", True, "text"),
    Key("extra_trailer", "", True, "text"),   # one more line under the agent's Co-authored-by, e.g. for the model
    Key("merge_mode", "auto", True, "choice", ("auto", "local", "remote")),
    Key("notify_command", [], True, "argv"),  # argv; {title} and {body} are filled in (agentkit/notify.py)
    Key("chief_context_messages", TUNABLE, False, "count"),
)}
LEGACY = {"language": "language", "extra_trailer": "squash_trailer", "notify_command": "notify_command"}
ONBOARDED = "onboarded"
VERSION = 1


class SettingsError(ValueError):
    pass


def base_dir() -> Path:
    if os.environ.get("AGEHA_SETTINGS_DIR"):
        return Path(os.environ["AGEHA_SETTINGS_DIR"])
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "ageha"


def user_file() -> Path:
    return base_dir() / "settings.json"


def project_root(path: Path) -> Path | None:
    """The repository `path` is in, the same for all its worktrees (its common git directory), or None."""
    try:
        p = subprocess.run(["git", "-C", str(path), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return Path(p.stdout.strip()).resolve() if p.returncode == 0 and p.stdout.strip() else None


def project_file(root: Path) -> Path:
    name = root.parent.name if root.name in (".git", ".bare") else root.name.removesuffix(".git")
    return base_dir() / "projects" / f"{name}-{hashlib.sha256(str(root).encode()).hexdigest()[:8]}.json"


def _read(f: Path) -> dict:
    try:
        d = json.loads(f.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise SettingsError(f"cannot read {f}: {e}") from e
    return d if isinstance(d, dict) else {}


def _write(f: Path, d: dict) -> None:
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, f)


def user() -> dict:
    return _read(user_file())


def project(root: Path | None) -> dict:
    return _read(project_file(root)) if root else {}


def onboarded() -> bool:
    return bool(user().get(ONBOARDED))


def get(name: str, repo: Path | None = None):
    """The value of a setting for work in `repo` (any path inside it, or None for the person's own)."""
    key = KEYS[name]
    if key.project and repo is not None:
        p = project(project_root(repo))
        if name in p:
            return p[name]
    u = user()
    if name in u:
        return u[name]
    if name in LEGACY:
        legacy = registry.overlay().get(LEGACY[name])
        if legacy:
            return legacy
    return tunables.value(name) if key.default is TUNABLE else key.default


def check(name: str, value: object) -> object:
    """`value` as the setting stores it; SettingsError when it does not fit."""
    if name not in KEYS:
        raise SettingsError(f"unknown setting {name!r}; known: {', '.join(KEYS)}")
    key = KEYS[name]
    if key.kind == "argv":
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError as e:
                raise SettingsError(f"{name} is a JSON list of strings, such as [\"notify-send\", \"{{title}}\"]") from e
        if not isinstance(value, list) or not all(isinstance(a, str) for a in value):
            raise SettingsError(f"{name} is a list of strings")
        return value
    if key.kind == "count":
        if isinstance(value, bool):
            raise SettingsError(f"{name} is a whole number of messages, 1 or more")
        if isinstance(value, int):
            n = value
        elif isinstance(value, str) and value.isascii() and value.isdigit():
            n = int(value)
        else:
            raise SettingsError(f"{name} is a whole number of messages, 1 or more")
        if n < 1:
            raise SettingsError(f"{name} is a whole number of messages, 1 or more")
        return n
    if not isinstance(value, str):
        raise SettingsError(f"{name} is text")
    value = value.strip()
    if key.kind == "choice" and value not in key.choices:
        raise SettingsError(f"{name} is one of {', '.join(key.choices)}")
    if name == "commit_email" and value and ("@" not in value or any(c.isspace() for c in value)):
        raise SettingsError("commit_email is an email address")
    if name == "language" and not value:
        raise SettingsError("language is a language code such as en or ja")
    return value


def set_user(values: dict, onboarding_done: bool = False) -> None:
    d = user()
    for name, value in values.items():
        d[name] = check(name, value)
    if onboarding_done:
        d[ONBOARDED] = VERSION
    _write(user_file(), d)


def set_project(root: Path, values: dict) -> Path:
    f = project_file(root)
    d = _read(f)
    for name, value in values.items():
        if not KEYS.get(name, Key(name, None, True, "text")).project:
            raise SettingsError(f"{name} is the same in every project; set it without --project")
        d[name] = check(name, value)
    d["path"] = str(root)  # which repository this file is for, for a person reading it
    _write(f, d)
    return f


def unset(name: str, root: Path | None = None) -> None:
    f = project_file(root) if root else user_file()
    d = _read(f)
    d.pop(name, None)
    _write(f, d)
