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
- the pinned Playwright MCP server (agentkit/browser.py MCP_PACKAGE) in ~/.local/share/ageha/browser and the
  Chromium of the Playwright it depends on, for `ageha browser serve`, which never fetches anything at run time
- the scheduled pass^k probe (`ageha eval --real`), a systemd user timer, only when the overlay sets
  "pass_k": {"on_calendar": "Sun 03:00", "k": 3}: every run calls real models and may cost money, so it is opt-in
- the scheduled manager sweep (`ageha manager`, roadmap team/S2), a systemd user timer, only when the overlay sets
  "manager": {"on_calendar": "*:0/10"}: it starts rechecks and resumes, so it is opt-in too
It never touches credentials, never upgrades anything that is not pinned in deps.json, and reports every change.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from agentkit import browser, fit, langgraph_env, panes, registry, store

REPO = Path(__file__).resolve().parent.parent
LIVE = Path.home() / ".config/agents"
# Paths written into other files (launcher links, hook commands) go through the live path when it is this checkout
# (usually a symlink to the main worktree of the bare repository), so moving the checkout never stales them.
ROOT = LIVE if LIVE.resolve() == REPO else REPO
HOME = Path.home()
BIN = Path(os.environ.get("AGEHA_BIN_DIR") or HOME / ".local/bin")
_INITIAL_VENV = langgraph_env.venv_dir()
VENV = _INITIAL_VENV
WORKMUX_CONFIG = HOME / ".config/workmux/config.yaml"
SYSTEMD = Path(os.environ.get("AGEHA_SYSTEMD_DIR") or HOME / ".config/systemd/user")
SYSTEMCTL = os.environ.get("AGEHA_SYSTEMCTL", "systemctl")
PASS_K_UNIT = "ageha-pass-k"
MANAGER_UNIT = "ageha-manager"

AGENT_LAUNCHER = ROOT / "bin/ageha-agent"
LINKS = {"ageha": ROOT / "bin/ageha", "agent-task": ROOT / "bin/agent-task", "agent-trace": ROOT / "bin/agent-trace",
         "agent-hygiene": ROOT / "bin/agent-hygiene", "ageha-agent": AGENT_LAUNCHER,
         "automode-off": ROOT / "bin/automode-off"}
EDIT_HOOK = f"python3 {ROOT / 'hooks/edit_check.py'}"
DECISIONS_HOOK = f"python3 {ROOT / 'hooks/decisions_notice.py'}"
# The orchestrator's own Claude Code config: the decision ledger goes to it at every session start (also after
# compaction and /clear). Never to the implementers' config dirs: the private ledger has no business there.
ORCHESTRATOR_SETTINGS = Path(os.environ.get("CLAUDE_CONFIG_DIR") or HOME / ".claude") / "settings.json"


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
    return _hook(settings, apply, "edit hook", "PostToolUse", EDIT_HOOK, {"matcher": "Edit|Write|MultiEdit"},
                 "start that model once with ageha-agent")


def _decisions_hook(apply: bool, settings: Path | None = None) -> Step:
    return _hook(settings or ORCHESTRATOR_SETTINGS, apply, "decisions hook", "SessionStart", DECISIONS_HOOK,
                 {}, "start Claude Code once", timeout=15)


def _hook(settings: Path, apply: bool, name: str, event: str, command: str, extra: dict, missing: str,
          timeout: int | None = None) -> Step:
    """Register `command` once under `event`; an entry for the same script from another checkout is replaced."""
    if not settings.is_file():
        return Step(name, False, f"{settings} not found ({missing})")
    script = command.split()[-1].rsplit("/", 2)[-2:]  # hooks/<file>.py
    data = json.loads(settings.read_text())
    entries = data.setdefault("hooks", {}).setdefault(event, [])
    ours = [e for e in entries if any(h.get("command", "").endswith("/".join(script)) for h in e.get("hooks", []))]
    if len(ours) == 1 and any(h.get("command") == command for h in ours[0].get("hooks", [])):
        return Step(name, True, "ok")
    if not apply:
        return Step(name, False, f"{event} {script[-1]} not registered (or registered from another checkout) "
                                 f"in {settings}")
    entries[:] = [e for e in entries if e not in ours]
    hook = {"type": "command", "command": command, **({"timeout": timeout} if timeout else {})}
    entries.append({**extra, "hooks": [hook]})
    tmp = settings.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    os.replace(tmp, settings)
    return Step(name, True, f"registered in {settings}")


def venv_python() -> Path:
    return langgraph_env.venv_python(VENV if VENV != _INITIAL_VENV else None)


def _venv(apply: bool) -> Step:
    pins = deps()["python"]
    want = [f"{name}=={version}" for name, version in sorted(pins.items())]
    py = venv_python()
    venv = py.parent.parent
    if py.is_file():
        p = subprocess.run([str(py), "-c", "import json, importlib.metadata as m; print(json.dumps("
                            "{n: m.version(n) for n in %r}))" % sorted(pins)], capture_output=True, text=True)
        if p.returncode == 0 and json.loads(p.stdout) == pins:
            return Step("venv", True, f"{venv} ({', '.join(want)})")
    if not apply:
        return Step("venv", False, f"{venv} missing or not at {', '.join(want)}")
    uv = shutil.which("uv")
    if not uv:
        return Step("venv", False, "uv is not installed")
    env = {**os.environ, "UV_PYTHON_DOWNLOADS": "never"}
    if not py.is_file():
        subprocess.run([uv, "venv", "-q", "--python", "/usr/bin/python3", str(venv)], check=True, env=env)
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


def trust_roots() -> list[Path]:
    """Where task worktrees are made: beside a bare repository under ~/dev (workmux), else the state directory."""
    return [Path.home() / "dev", store.ROOT / "worktrees"]


def _trust(apply: bool) -> list[Step]:
    """The implementer works interactively in a Rex pane only where its Claude Code config trusts the worktree
    (agentkit/panes.py); otherwise Claude Code would first ask whether to trust the folder, and nobody answers."""
    steps, seen = [], set()
    for m in registry.load().values():
        cfg = m.config_dir()
        if cfg is None or cfg in seen:
            continue
        seen.add(cfg)
        roots = [r for r in trust_roots() if not panes.trusted(cfg, r)]
        if roots and apply:
            panes.trust(cfg, roots)
            steps.append(Step(f"trust {cfg}", True, "now trusts " + ", ".join(map(str, roots))))
        else:
            steps.append(Step(f"trust {cfg}", not roots, "untrusted: " + ", ".join(map(str, roots)) if roots
                              else "trusts the worktree roots"))
    return steps


def _connections() -> list[Step]:
    """A model behind an endpoint needs the adapter's port and the id the server serves (overlay values)."""
    steps = []
    for m in registry.load().values():
        if m.endpoint:
            missing = [k for k, v in (("proxy_port", m.proxy_port), ("model_id", m.model_id)) if not v]
            steps.append(Step(f"connection {m.name}", not missing,
                              f"set {', '.join(missing)} in {registry.overlay_path()}" if missing else m.endpoint))
    return steps


def _units(unit: str, description: str, exec_args: str, on_calendar: str) -> dict[str, str]:
    return {
        f"{unit}.service": f"[Unit]\nDescription={description}\n\n"
                           f"[Service]\nType=oneshot\nEnvironment=AGENT_TO_AGENT=1\n"
                           f"ExecStart={BIN / 'ageha'} {exec_args}\n",
        f"{unit}.timer": f"[Unit]\nDescription=Run {unit}.service on schedule\n\n"
                         f"[Timer]\nOnCalendar={on_calendar}\nPersistent=true\n\n"
                         "[Install]\nWantedBy=timers.target\n",
    }


def pass_k_units(cfg: dict) -> dict[str, str]:
    k = int(cfg.get("k", 3))
    return _units(PASS_K_UNIT, "ageha pass^k probe with the real models (ageha eval --real)",
                  f"eval --real -k {k}", cfg["on_calendar"])


def manager_units(cfg: dict) -> dict[str, str]:
    return _units(MANAGER_UNIT, "ageha manager sweep (ageha manager)", "manager", cfg["on_calendar"])


def _timer(apply: bool, name: str, key: str, units_of, summary) -> Step:
    """A systemd user timer that exists only while the overlay sets `key` (with `on_calendar`)."""
    cfg = registry.overlay().get(key)
    current = units_of({"on_calendar": "-"})
    timer = SYSTEMD / next(n for n in current if n.endswith(".timer"))
    if not cfg:
        if timer.exists():
            if not apply:
                return Step(name, False, "installed but no longer in the overlay; setup removes it")
            subprocess.run([SYSTEMCTL, "--user", "disable", "--now", timer.name], capture_output=True)
            for n in current:
                (SYSTEMD / n).unlink(missing_ok=True)
            return Step(name, True, "removed (not in the overlay)")
        return Step(name, True, f'off (opt-in: "{key}" in {registry.overlay_path()})')
    if "on_calendar" not in cfg:
        return Step(name, False, f'set {key}.on_calendar in {registry.overlay_path()}')
    units = units_of(cfg)
    stale = [n for n, body in units.items() if not (SYSTEMD / n).is_file() or (SYSTEMD / n).read_text() != body]
    if not stale:
        return Step(name, True, summary(cfg))
    if not apply:
        return Step(name, False, f"{', '.join(stale)} missing or out of date")
    SYSTEMD.mkdir(parents=True, exist_ok=True)
    for n in stale:
        (SYSTEMD / n).write_text(units[n])
    subprocess.run([SYSTEMCTL, "--user", "daemon-reload"], capture_output=True)
    p = subprocess.run([SYSTEMCTL, "--user", "enable", "--now", timer.name], capture_output=True, text=True)
    return Step(name, p.returncode == 0, f"installed: {summary(cfg)}" if p.returncode == 0 else p.stderr.strip())


def _pass_k(apply: bool) -> Step:
    return _timer(apply, "pass^k timer", "pass_k", pass_k_units,
                  lambda cfg: f"{cfg['on_calendar']}, k={cfg.get('k', 3)}")


def _manager(apply: bool) -> Step:
    return _timer(apply, "manager timer", "manager", manager_units, lambda cfg: str(cfg["on_calendar"]))


def _browser(apply: bool) -> Step:
    """The pinned MCP server and its Chromium. With apply, npm installs the package only when it is missing; the
    `playwright install chromium` of that package always runs (idempotent), so a failed download is retried."""
    pkg = browser.MCP_PACKAGE
    meta = browser.install_dir() / "node_modules" / "@playwright" / "mcp" / "package.json"
    try:
        has_pkg = browser.mcp_bin().exists() and json.loads(meta.read_text()).get("version") == pkg.rsplit("@", 1)[1]
    except (OSError, ValueError):
        has_pkg = False
    cache = Path.home() / ".cache" / "ms-playwright"
    has_chromium = cache.is_dir() and any(d.is_dir() and d.name.startswith("chromium-") for d in cache.iterdir())
    if not apply:
        if has_pkg and has_chromium:
            return Step("browser", True, pkg)
        return Step("browser", False, "chromium not installed" if has_pkg else "not installed")
    cmds = []
    if not has_pkg:
        npm = shutil.which("npm")
        if not npm:
            return Step("browser", False, "npm is not installed")
        cmds.append([npm, "install", "--prefix", str(browser.install_dir()), "--no-fund", "--no-audit", pkg])
    cmds.append([str(browser.install_dir() / "node_modules" / ".bin" / "playwright"), "install", "chromium"])
    for cmd in cmds:
        try:
            p = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True)
        except OSError as e:
            return Step("browser", False, f"{Path(cmd[0]).name}: {e}")
        if p.returncode:
            last = ((p.stderr or p.stdout).strip().splitlines() or [f"exit {p.returncode}"])[-1]
            return Step("browser", False, f"{Path(cmd[0]).name} {cmd[1]} failed: {last}")
    return Step("browser", True, pkg)


def run(apply: bool) -> list[Step]:
    steps = [_link(n, t, apply) for n, t in links().items()]
    steps += _connections()
    steps += _edit_hooks(apply)
    steps.append(_decisions_hook(apply))
    steps += _trust(apply)
    try:
        steps.append(_venv(apply))
    except (subprocess.CalledProcessError, OSError, ValueError) as e:
        steps.append(Step("venv", False, f"{type(e).__name__}: {e}"))
    steps.append(_workmux())
    steps.append(_pass_k(apply))
    steps.append(_manager(apply))
    steps.append(_browser(apply))
    return steps


def main(argv: list[str]) -> int:
    apply = "--check" not in argv
    steps = run(apply)
    for s in steps:
        print(f"{'OK ' if s.ok else 'NG '} {s.name}: {s.detail}")
    return 0 if all(s.ok for s in steps) else 1
