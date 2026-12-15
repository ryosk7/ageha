"""A browser for agents (D-0067, roadmap environment/S6): the repository's dev server and a headless Playwright
MCP server run together in a network namespace with only loopback, speaking MCP on the command's stdio.

`argv` builds the bwrap command (`ageha browser serve` execs it): the root read-only, $HOME an empty tmpfs with
only the implementer sandbox's read set visible, /tmp and /run empty, writable only the repository and the out
dir, PATH led by the repository's detected toolchain. Inside, `inner` starts the dev server (stdin /dev/null: stdin is the MCP request stream), waits for its port,
then forks: the child execs the pinned MCP server `ageha setup` installed (never fetched here), the parent waits
for it and terminates the dev server's group.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

from . import runtimes, toolchain, tunables

MCP_PACKAGE = "@playwright/mcp@0.0.87"
CODE = "import sys; sys.path.insert(0, sys.argv.pop(1)); from agentkit.browser import main; sys.exit(main(sys.argv[1:]))"
CHECKOUT = Path(__file__).resolve().parent.parent

# The Playwright MCP tools an agent may call: reviewers only look, the implementer also operates the page. Never
# browser_evaluate, browser_file_upload or browser_run_code (arbitrary code in the page, files into it).
LOOK = tuple(f"mcp__playwright__{t}" for t in (
    "browser_navigate", "browser_snapshot", "browser_take_screenshot", "browser_console_messages",
    "browser_network_requests", "browser_wait_for", "browser_navigate_back", "browser_tabs", "browser_resize",
    "browser_close"))
OPERATE = LOOK + tuple(f"mcp__playwright__{t}" for t in (
    "browser_click", "browser_type", "browser_fill_form", "browser_press_key", "browser_select_option",
    "browser_hover", "browser_drag", "browser_handle_dialog"))


def install_dir() -> Path:
    """Where `ageha setup` installs MCP_PACKAGE: $XDG_DATA_HOME/ageha/browser (default ~/.local/share/...)."""
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "ageha" / "browser"


def mcp_bin() -> Path:
    return install_dir() / "node_modules" / ".bin" / "playwright-mcp"


def _config(repo: Path) -> dict:
    p = Path(repo) / ".ageha" / "browser.json"
    return json.loads(p.read_text()) if p.is_file() else {}


def dev_command(repo: Path) -> list[str] | None:
    """The dev server command: .ageha/browser.json `dev`, else an executable bin/dev, else `npm run dev` when
    package.json has a `dev` script, else None."""
    repo = Path(repo)
    if (dev := _config(repo).get("dev")) is not None:
        if not isinstance(dev, list):
            raise ValueError(f".ageha/browser.json: dev must be a list of strings, not {dev!r}")
        return [str(a) for a in dev]
    if (repo / "bin" / "dev").is_file() and os.access(repo / "bin" / "dev", os.X_OK):
        return [str(repo / "bin" / "dev")]
    pkg = repo / "package.json"
    if pkg.is_file() and "dev" in (json.loads(pkg.read_text()).get("scripts") or {}):
        return ["npm", "run", "dev"]
    return None


def available(repo: Path) -> bool:
    """The browser can be served for `repo`: the MCP server is installed and the repository has a dev command.
    A malformed .ageha/browser.json or package.json means no browser, never an error in the agent call."""
    try:
        return mcp_bin().exists() and dev_command(repo) is not None
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def mcp_config(repo: Path, out_dir: Path) -> dict:
    """The MCP config that serves the browser for `repo` (the server runs in the agent's cwd, the repository)."""
    return {"mcpServers": {"playwright": {"command": str(CHECKOUT / "bin" / "ageha"),
                                          "args": ["browser", "serve", "--out", str(out_dir)]}}}


def dev_port(repo: Path) -> int:
    return int(_config(repo).get("port", 3000))


def read_paths(repo: Path) -> list[str]:
    """Existing read-only sources under $HOME, as the implementer sandbox reads them; $HOME, its ancestors and the
    SECRET_PATHS locations are dropped, and paths outside $HOME are left to `--ro-bind / /`."""
    home = Path.home()
    cands = [*(Path(p).expanduser() for p in runtimes.TOOLCHAIN_READ),
             *map(Path, toolchain.detect(Path(repo), dict(os.environ)).read),
             *map(Path, runtimes._git_dirs(Path(repo))[0]), *map(Path, runtimes._venv_read_paths()),
             home / ".cache" / "ms-playwright", install_dir(), Path(sys.prefix), CHECKOUT]
    return list(dict.fromkeys(str(p) for p in cands if p.exists() and not toolchain._forbidden(p, home)))


def argv(repo: Path, out_dir: Path) -> list[str]:
    home, repo, out_dir = str(Path.home()), str(repo), str(out_dir)
    a = ["bwrap", "--unshare-net", "--unshare-pid", "--die-with-parent", "--ro-bind", "/", "/", "--dev", "/dev",
         "--proc", "/proc", "--tmpfs", "/tmp", "--tmpfs", "/run", "--tmpfs", home]
    for p in read_paths(Path(repo)):
        a += ["--ro-bind", p, p]
    # the dev server runs with the repository's toolchain first on PATH, as the implementer sandbox does
    path = os.pathsep.join((*toolchain.detect(Path(repo), dict(os.environ)).path,
                            *([os.environ["PATH"]] if os.environ.get("PATH") else [])))
    a += ["--bind", repo, repo, "--bind", out_dir, out_dir, "--setenv", "npm_config_logs_dir", out_dir,
          "--setenv", "PATH", path,
          "--chdir", repo, "--", sys.executable, "-I", "-c", CODE, str(CHECKOUT), "inner", repo, out_dir,
          str(tunables.value("browser_port_wait_s"))]  # read here: the facts dir is hidden inside
    return a


def _loopback(log, flags: Path = Path("/sys/class/net/lo/flags")) -> None:
    """Bring lo up when it is down (bwrap --unshare-net normally does); a failure is logged, never fatal. The
    output of `ip` is captured: this process's stdout is the MCP stream."""
    try:
        up = int(flags.read_text(), 16) & 1  # IFF_UP
    except (OSError, ValueError):
        up = 1
    if up:
        return
    try:
        r = subprocess.run(["ip", "link", "set", "lo", "up"], stdin=subprocess.DEVNULL, capture_output=True, text=True)
        if r.returncode:
            log.write(f"ageha browser: ip link set lo up failed: {r.stderr.strip()}\n")
    except OSError as exc:
        log.write(f"ageha browser: ip link set lo up failed: {exc}\n")


def _wait_port(proc: subprocess.Popen, port: int, wait_s: float, log) -> None:
    deadline = time.monotonic() + wait_s
    while True:
        if (rc := proc.poll()) is not None:
            log.write(f"ageha browser: the dev server exited with {rc} before 127.0.0.1:{port} accepted\n")
            return
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            return
        except OSError:
            if time.monotonic() > deadline:
                log.write(f"ageha browser: 127.0.0.1:{port} did not accept within {wait_s:g} s\n")
                return
            time.sleep(0.2)


def _stop(proc: subprocess.Popen) -> None:
    for sig, grace in ((signal.SIGTERM, 5), (signal.SIGKILL, None)):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            pass
        try:
            proc.wait(grace)
            return
        except subprocess.TimeoutExpired:
            continue


def inner(repo: Path, out_dir: Path, wait_s: float) -> int:
    """Inside the namespace: dev server, then the MCP server on this process's stdio; its exit status."""
    repo, out_dir = Path(repo), Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    proc = None
    with open(out_dir / "dev.log", "a") as log:
        _loopback(log)
        try:
            cmd, port = dev_command(repo), dev_port(repo)
        except (OSError, ValueError, TypeError, AttributeError) as exc:  # a broken config: the MCP server still starts
            log.write(f"ageha browser: no dev server: {exc}\n")
            cmd = None
        if cmd is not None:
            log.flush()
            try:
                proc = subprocess.Popen(cmd, cwd=repo, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                        start_new_session=True)
            except OSError as exc:
                log.write(f"ageha browser: the dev server did not start: {exc}\n")
            if proc is not None:
                _wait_port(proc, port, wait_s, log)
    if not mcp_bin().exists():
        msg = "ageha browser: not installed; run ageha setup\n"
        with open(out_dir / "dev.log", "a") as log:
            log.write(msg)
        sys.stderr.write(msg)
        if proc is not None:
            _stop(proc)
        return 1
    # --browser chromium: Playwright's bundled Chromium (~/.cache/ms-playwright), not the branded Chrome channel
    mcp = [str(mcp_bin()), "--browser", "chromium", "--headless", "--isolated", "--output-dir",
           str(out_dir), "--no-sandbox"]
    pid = os.fork()
    if pid == 0:
        try:
            os.execv(mcp[0], mcp)
        finally:
            os._exit(127)
    # SIGTERM/SIGHUP (the MCP client closing) go to the MCP server, so this parent still stops the dev server.
    old = {sig: signal.signal(sig, lambda s, _f: os.kill(pid, s)) for sig in (signal.SIGTERM, signal.SIGHUP)}
    try:
        _, status = os.waitpid(pid, 0)
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)
    if proc is not None:
        _stop(proc)
    rc = os.waitstatus_to_exitcode(status)
    return rc if rc >= 0 else 128 - rc


def main(args: list[str]) -> int:
    if len(args) == 4 and args[0] == "inner":
        return inner(Path(args[1]), Path(args[2]), float(args[3]))
    print("usage: agentkit.browser inner REPO OUT WAIT_S", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
