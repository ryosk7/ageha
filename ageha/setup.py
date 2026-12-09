"""ageha setup: make this machine match the repository (idempotent). `ageha setup --check` only reports.

What it manages, and why each piece exists:
- launchers in ~/.local/bin -> bin/ and local/ of this repository (one source of truth, updated by git pull), plus
  the extra names listed in AGEHA_LOCAL_ALIASES (local.env) for the local agent's launcher
- the machine-local settings of the local agent (~/.config/ageha/local.env: model, llama.cpp address, config dir);
  they never go into the repository
- the per-edit check hook (hooks/edit_check.py) in the implementer's Claude Code settings: syntax errors reach the
  implementer at once
- a uv virtualenv with the pinned LangGraph (deps.json) for multi-agent flows (`ageha council`)
- workmux's update check stays off (updates go through `ageha deps`)
It never touches credentials, never upgrades anything that is not pinned in deps.json, and reports every change.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from agentkit import registry

REPO = Path(__file__).resolve().parent.parent
HOME = Path.home()
BIN = Path(os.environ.get("AGEHA_BIN_DIR") or HOME / ".local/bin")
VENV = Path(os.environ.get("AGEHA_VENV") or HOME / ".local/share/ageha/venv")
WORKMUX_CONFIG = HOME / ".config/workmux/config.yaml"

LOCAL_LAUNCHER = REPO / "local/ageha-local"
LINKS = {"ageha": REPO / "bin/ageha", "agent-task": REPO / "bin/agent-task", "agent-trace": REPO / "bin/agent-trace",
         "agent-hygiene": REPO / "bin/agent-hygiene", "ageha-local": LOCAL_LAUNCHER,
         "ageha-local-automode-off": REPO / "bin/ageha-local-automode-off"}
LOCAL_REQUIRED = ("AGEHA_LOCAL_MODEL", "AGEHA_LOCAL_UPSTREAM_HOST", "AGEHA_LOCAL_CONFIG_DIR")


def links() -> dict[str, Path]:
    aliases = registry.local_env().get("AGEHA_LOCAL_ALIASES", "").split()
    return {**LINKS, **{a: LOCAL_LAUNCHER for a in aliases}}


def implementer_settings() -> Path | None:
    """settings.json of the implementer's Claude Code config dir (AGEHA_IMPLEMENTER_SETTINGS overrides)."""
    if os.environ.get("AGEHA_IMPLEMENTER_SETTINGS"):
        return Path(os.environ["AGEHA_IMPLEMENTER_SETTINGS"])
    config_dir = registry.primary("implement").config_dir()
    return config_dir / "settings.json" if config_dir else None
EDIT_HOOK = f"python3 {REPO / 'hooks/edit_check.py'}"


@dataclass
class Step:
    name: str
    ok: bool
    detail: str


def deps() -> dict:
    return json.loads((REPO / "deps.json").read_text())


def _link(name: str, target: Path, apply: bool) -> Step:
    link = BIN / name
    if link.is_symlink() and link.resolve() == target.resolve():
        return Step(f"link {name}", True, "ok")
    if not apply:
        return Step(f"link {name}", False, f"{link} should point to {target}")
    BIN.mkdir(parents=True, exist_ok=True)
    if link.exists() or link.is_symlink():
        backup = link.with_name(f"{name}.bak-ageha")
        if not backup.exists():
            link.rename(backup)
        else:
            link.unlink()
    link.symlink_to(target)
    return Step(f"link {name}", True, f"linked to {target}")


def _edit_hook(apply: bool) -> Step:
    settings = implementer_settings()
    if not settings or not settings.is_file():
        return Step("implementer edit hook", False, f"{settings} not found (start the implementer once)")
    data = json.loads(settings.read_text())
    post = data.setdefault("hooks", {}).setdefault("PostToolUse", [])
    ours = [e for e in post if any(h.get("command", "").endswith("hooks/edit_check.py") for h in e.get("hooks", []))]
    if len(ours) == 1 and any(h.get("command") == EDIT_HOOK for h in ours[0].get("hooks", [])):
        return Step("implementer edit hook", True, "ok")
    if not apply:
        return Step("implementer edit hook", False, f"PostToolUse edit_check.py not registered (or registered from "
                                                    f"another checkout) in {settings}")
    post[:] = [e for e in post if e not in ours]  # an entry from another checkout is replaced, never duplicated
    post.append({"matcher": "Edit|Write|MultiEdit", "hooks": [{"type": "command", "command": EDIT_HOOK}]})
    tmp = settings.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    os.replace(tmp, settings)
    return Step("implementer edit hook", True, f"registered in {settings}")


def venv_python() -> Path:
    return VENV / "bin/python"


def _venv(apply: bool) -> Step:
    pins = deps()["python"]
    want = [f"{name}=={version}" for name, version in sorted(pins.items())]
    py = venv_python()
    if py.is_file():
        p = subprocess.run([str(py), "-c", "import json, importlib.metadata as m; print(json.dumps("
                            "{n: m.version(n) for n in %r}))" % sorted(pins)], capture_output=True, text=True)
        if p.returncode == 0 and json.loads(p.stdout) == pins:
            return Step("venv", True, f"{VENV} ({', '.join(want)})")
    if not apply:
        return Step("venv", False, f"{VENV} missing or not at {', '.join(want)}")
    uv = shutil.which("uv")
    if not uv:
        return Step("venv", False, "uv is not installed")
    env = {**os.environ, "UV_PYTHON_DOWNLOADS": "never"}
    if not py.is_file():
        subprocess.run([uv, "venv", "-q", "--python", "/usr/bin/python3", str(VENV)], check=True, env=env)
    subprocess.run([uv, "pip", "install", "-q", "--python", str(py), *want], check=True, env=env)
    return Step("venv", True, f"installed {', '.join(want)}")


def _workmux() -> Step:
    if not shutil.which("workmux"):
        return Step("workmux", False, "workmux is not installed")
    cfg = WORKMUX_CONFIG.read_text() if WORKMUX_CONFIG.is_file() else ""
    off = "auto_update_check: false" in cfg or os.environ.get("WORKMUX_NO_UPDATE_CHECK") == "1"
    v = subprocess.run(["workmux", "--version"], capture_output=True, text=True).stdout.strip()
    pinned = deps()["tools"].get("workmux", "")
    detail = f"{v} (pinned {pinned})" + ("" if off else "; update check is ON (set auto_update_check: false)")
    return Step("workmux", off and pinned in v, detail)


def _local_env() -> Step:
    """The local agent's model, server address and config dir are machine-local, never in the (public) repository."""
    env, path = registry.local_env(), registry.local_env_path()
    missing = [k for k in LOCAL_REQUIRED if not env.get(k)]
    if missing:
        return Step("local agent settings", False, f"set {', '.join(missing)} in {path}")
    return Step("local agent settings", True, str(path))


def run(apply: bool) -> list[Step]:
    steps = [_link(n, t, apply) for n, t in links().items()]
    steps.append(_local_env())
    steps.append(_edit_hook(apply))
    try:
        steps.append(_venv(apply))
    except (subprocess.CalledProcessError, OSError, ValueError) as e:
        steps.append(Step("venv", False, f"{type(e).__name__}: {e}"))
    steps.append(_workmux())
    return steps


def main(argv: list[str]) -> int:
    apply = "--check" not in argv
    steps = run(apply)
    for s in steps:
        print(f"{'OK ' if s.ok else 'NG '} {s.name}: {s.detail}")
    return 0 if all(s.ok for s in steps) else 1
