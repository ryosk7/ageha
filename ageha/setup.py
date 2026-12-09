"""ageha setup: make this machine match the repository (idempotent). `ageha setup --check` only reports.

What it manages, and why each piece exists:
- launchers in ~/.local/bin -> bin/ of this repository (one source of truth, updated by git pull), plus every
  alias of a model profile -> bin/ageha-agent (an interactive session on that model)
- the connection settings of models behind an endpoint (~/.config/ageha/models.local.json); machine-specific
  values never go into the repository
- the per-edit check hook (hooks/edit_check.py) in the dedicated Claude Code config dir of every model that can
  implement: syntax errors reach the implementer at once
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

from agentkit import fit, registry

REPO = Path(__file__).resolve().parent.parent
HOME = Path.home()
BIN = Path(os.environ.get("AGEHA_BIN_DIR") or HOME / ".local/bin")
VENV = Path(os.environ.get("AGEHA_VENV") or HOME / ".local/share/ageha/venv")
WORKMUX_CONFIG = HOME / ".config/workmux/config.yaml"

AGENT_LAUNCHER = REPO / "bin/ageha-agent"
LINKS = {"ageha": REPO / "bin/ageha", "agent-task": REPO / "bin/agent-task", "agent-trace": REPO / "bin/agent-trace",
         "agent-hygiene": REPO / "bin/agent-hygiene", "ageha-agent": AGENT_LAUNCHER,
         "automode-off": REPO / "bin/automode-off"}
EDIT_HOOK = f"python3 {REPO / 'hooks/edit_check.py'}"


def links() -> dict[str, Path]:
    return {**LINKS, **{alias: AGENT_LAUNCHER for alias in registry.aliases()}}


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


def _edit_hooks(apply: bool) -> list[Step]:
    """One step per dedicated config dir of a model that can implement."""
    dirs = {m.dedicated_config_dir() for m in fit.able("implement", registry.load()) if m.dedicated_config_dir()}
    return [_edit_hook(d / "settings.json", apply) for d in sorted(dirs)]


def _edit_hook(settings: Path, apply: bool) -> Step:
    if not settings.is_file():
        return Step("edit hook", False, f"{settings} not found (start that model once with ageha-agent)")
    data = json.loads(settings.read_text())
    post = data.setdefault("hooks", {}).setdefault("PostToolUse", [])
    ours = [e for e in post if any(h.get("command", "").endswith("hooks/edit_check.py") for h in e.get("hooks", []))]
    if len(ours) == 1 and any(h.get("command") == EDIT_HOOK for h in ours[0].get("hooks", [])):
        return Step("edit hook", True, "ok")
    if not apply:
        return Step("edit hook", False, f"PostToolUse edit_check.py not registered (or registered from "
                                                    f"another checkout) in {settings}")
    post[:] = [e for e in post if e not in ours]  # an entry from another checkout is replaced, never duplicated
    post.append({"matcher": "Edit|Write|MultiEdit", "hooks": [{"type": "command", "command": EDIT_HOOK}]})
    tmp = settings.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    os.replace(tmp, settings)
    return Step("edit hook", True, f"registered in {settings}")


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


def _connections() -> list[Step]:
    """A model behind an endpoint needs the adapter's port and the id the server serves (overlay values)."""
    steps = []
    for m in registry.load().values():
        if m.endpoint:
            missing = [k for k, v in (("proxy_port", m.proxy_port), ("model_id", m.model_id)) if not v]
            steps.append(Step(f"connection {m.name}", not missing,
                              f"set {', '.join(missing)} in {registry.overlay_path()}" if missing else m.endpoint))
    return steps


def run(apply: bool) -> list[Step]:
    steps = [_link(n, t, apply) for n, t in links().items()]
    steps += _connections()
    steps += _edit_hooks(apply)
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
