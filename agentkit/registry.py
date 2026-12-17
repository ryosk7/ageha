"""Model profiles (models.json) merged with this machine's overlay (~/.config/ageha/models.local.json).

A model is the same kind of thing wherever it runs: traits that say what it is good at, and the connection that
reaches it. agentkit/fit.py turns traits into decisions; agentkit/runtimes.py turns the connection into a call.
Nothing here or elsewhere in the code branches on a model's name (tests/test_no_model_names.py).

Traits (1 weak .. 3 strong): reasoning, calibration (blocks only on real defects), structured (schema-valid
output), tool_use (edits and runs tools well). Limits: max_output_tokens, good_diff_lines (largest diff it
finishes reliably), concurrency (calls served at once), cost (relative), thinking_runaway (spends its output on
thinking unless capped). family: models of one family share blind spots.
Connection: runtime (claude-code | codex-cli | agy-cli), command, model_id (passed to the runtime; unset = its
default), endpoint (an Anthropic-compatible server used through adapters/anthropic_proxy.py), proxy_port,
config_dir (a dedicated Claude Code config dir), egress (false only when the data stays on this machine; the
default true keeps secrets from being sent), aliases (command names for interactive use), command_env (an env
var that overrides the command; tests use it for fakes), disabled.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TRAITS = ("reasoning", "calibration", "structured", "tool_use")
DEFAULT_COMMAND = {"claude-code": "claude", "codex-cli": "codex", "agy-cli": "agy"}  # the CLI of each runtime


def registry_path() -> Path:
    return Path(os.environ.get("AGEHA_REGISTRY") or ROOT / "models.json")


def overlay_path() -> Path:
    if os.environ.get("AGEHA_MODELS_OVERLAY"):
        return Path(os.environ["AGEHA_MODELS_OVERLAY"])
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "ageha" / "models.local.json"


def overlay() -> dict:
    f = overlay_path()
    return json.loads(f.read_text()) if f.is_file() else {}


@dataclass(frozen=True)
class Model:
    name: str
    runtime: str
    family: str
    reasoning: int = 1
    calibration: int = 1
    structured: int = 1
    tool_use: int = 1
    max_output_tokens: int = 8192
    good_diff_lines: int = 300
    concurrency: int = 1
    cost: int = 1
    thinking_runaway: bool = False
    command_name: str = ""
    command_env: str = ""
    model_id: str = ""
    endpoint: str = ""
    proxy_port: int = 0
    config_dir_value: str = ""
    egress: bool = True
    aliases: tuple[str, ...] = ()

    def command(self) -> str:
        if self.command_env and os.environ.get(self.command_env):
            return os.environ[self.command_env]
        return shutil.which(self.command_name) or str(Path.home() / ".local/bin" / self.command_name)

    def dedicated_config_dir(self) -> Path | None:
        """Its own Claude Code config dir, if it has one (settings, hooks and transcripts live there)."""
        return Path(os.path.expanduser(self.config_dir_value)) if self.config_dir_value else None

    def config_dir(self) -> Path | None:
        """Where its Claude Code transcripts are: the dedicated dir, else the default one."""
        if self.runtime != "claude-code":
            return None
        return self.dedicated_config_dir() or Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def _model(name: str, d: dict) -> Model:
    ints = {k: int(d[k]) for k in (*TRAITS, "max_output_tokens", "good_diff_lines", "concurrency", "cost",
                                   "proxy_port") if k in d}
    return Model(name=name, runtime=d["runtime"], family=d.get("family", name), **ints,
                 thinking_runaway=bool(d.get("thinking_runaway", False)), command_name=d.get("command", DEFAULT_COMMAND.get(d["runtime"], "")),
                 command_env=d.get("command_env", ""), model_id=d.get("model_id", ""), endpoint=d.get("endpoint", ""),
                 config_dir_value=d.get("config_dir", ""), egress=bool(d.get("egress", True)),
                 aliases=tuple(d.get("aliases", ())))


def load(repo: Path | None = None) -> dict[str, Model]:
    base = json.loads(registry_path().read_text())["models"]
    local = overlay().get("models", {})
    names = [*base, *(n for n in local if n not in base)]
    merged = {n: {**base.get(n, {}), **local.get(n, {})} for n in names}
    disabled: set[str] = set()
    if repo is not None:
        from . import settings
        raw = settings.get("disabled_models", Path(repo))
        if not isinstance(raw, list) or not all(isinstance(n, str) for n in raw):
            raise SystemExit("ageha: project 'disabled_models' must be a list of model names")
        disabled = set(raw)
    return {n: _model(n, d) for n, d in merged.items()
            if "runtime" in d and not d.get("disabled") and n not in disabled}


def get(name: str, repo: Path | None = None) -> Model:
    models = load(repo)
    if name not in models:
        raise SystemExit(f"ageha: unknown model {name!r}; known: {sorted(models)}")
    return models[name]


def aliases(repo: Path | None = None) -> dict[str, str]:
    """Interactive command name -> model name."""
    return {alias: m.name for m in load(repo).values() for alias in m.aliases}


def roles(repo: Path | None = None) -> dict[str, str]:
    """Role pins: machine overlay updated with the repository's `roles` setting (when `repo` is given)."""
    raw = overlay().get("roles")
    if raw is None:
        out: dict[str, str] = {}
    else:
        if not isinstance(raw, dict):
            raise SystemExit("ageha: overlay 'roles' must be an object mapping role names to model names")
        bad = [k for k, v in raw.items() if not isinstance(k, str) or not isinstance(v, str)]
        if bad:
            raise SystemExit(f"ageha: overlay 'roles' must map role names to model names (bad: {', '.join(map(str, bad))})")
        out = dict(raw)
    if repo is not None:
        from . import settings
        proj = settings.get("roles", Path(repo))
        if not isinstance(proj, dict):
            raise SystemExit("ageha: project 'roles' must be an object mapping role names to model names")
        bad = [k for k, v in proj.items() if not isinstance(k, str) or not isinstance(v, str)]
        if bad:
            raise SystemExit(f"ageha: project 'roles' must map role names to model names (bad: {', '.join(map(str, bad))})")
        out.update(proj)
    return out


def self_review_until() -> float:
    """Until when (epoch seconds) a model may review its own work and its own amendment, each call in a fresh
    context (pinned, or derived when no other model can take the role: fit.team): the overlay's
    `self_review_until`, an ISO-8601 time with its zone. The person's temporary opt-in for when no other model
    can review (D-0063); 0 when unset, so the default is never. `independence: "session"` allows it lastingly."""
    raw = overlay().get("self_review_until")
    if raw is None:
        return 0.0
    try:
        at = datetime.fromisoformat(raw) if isinstance(raw, str) else None
    except ValueError:
        at = None
    if at is None or at.tzinfo is None:
        raise SystemExit("ageha: overlay 'self_review_until' must be an ISO-8601 time with its zone, "
                         "e.g. 2026-12-15T23:40:00+00:00")
    return at.timestamp()


INDEPENDENCE = ("model", "session")


def independence() -> str:
    """How review independence is counted: the overlay's `independence`, "model" when unset (a model never reviews
    its own work or its own amendment), or "session" (D-0064: the same model may implement, review, amend and
    mentor, each call in a fresh context with no implementer transcript)."""
    raw = overlay().get("independence", "model")
    if raw not in INDEPENDENCE:
        raise SystemExit(f"ageha: overlay 'independence' must be \"model\" or \"session\", not {raw!r}")
    return raw


def self_review_allowed(now: float | None = None) -> bool:
    """True under `independence: "session"`, else before `self_review_until`."""
    if independence() == "session":
        return True
    return (time.time() if now is None else now) < self_review_until()

