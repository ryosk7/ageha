"""`ageha browser serve` (agentkit/browser.py; roadmap environment/S6, D-0067): the dev server and a headless MCP
server in a loopback-only namespace. No real bwrap, browser or network: bwrap is only built as an argv, and the
inner part runs with a fake installed `playwright-mcp` (under a temp XDG_DATA_HOME) and a fake dev server on
loopback."""

from __future__ import annotations

import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentkit import browser, tunables  # noqa: E402


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def write_exec(p: Path, text: str) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    p.chmod(0o755)
    return p


def gone(pid: int, wait: float = 5.0) -> bool:
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.out = self.root / "out"
        self.data = self.root / "data"
        self.mcp = self.data / "ageha" / "browser" / "node_modules" / ".bin" / "playwright-mcp"
        write_exec(self.mcp, '#!/bin/sh\nprintf "%s\\n" "$0" "$@" > "$MCP_ARGS"\n'
                             'if [ -n "$MCP_STDIN" ]; then cat > "$MCP_STDIN"; fi\n')

    def tearDown(self):
        self.tmp.cleanup()

    def fake_dev(self, port: int) -> Path:
        """A .ageha/browser.json dev server that records its pid and whether fd 0 is /dev/null, then listens."""
        rec = self.root / "dev.json"
        code = ("import json, os, socket, sys\n"
                "s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
                "s.bind(('127.0.0.1', int(sys.argv[1]))); s.listen()\n"
                "null = os.fstat(0).st_rdev == os.stat('/dev/null').st_rdev\n"
                "open(sys.argv[2], 'w').write(json.dumps({'pid': os.getpid(), 'devnull': null}))\n"
                "while True: s.accept()[0].close()\n")
        (self.repo / ".ageha").mkdir()
        (self.repo / ".ageha" / "browser.json").write_text(
            json.dumps({"dev": [sys.executable, "-c", code, str(port), str(rec)], "port": port}))
        return rec

    def env(self) -> dict:
        return {**os.environ, "XDG_DATA_HOME": str(self.data),
                "MCP_ARGS": str(self.root / "mcp.args"), "MCP_STDIN": str(self.root / "mcp.stdin")}

    def args(self) -> list[str]:
        return (self.root / "mcp.args").read_text().splitlines()


class DevCommandTest(Base):
    def test_order_and_port(self):  # G2
        self.assertIsNone(browser.dev_command(self.repo))
        self.assertEqual(browser.dev_port(self.repo), 3000)
        (self.repo / "package.json").write_text(json.dumps({"scripts": {"build": "x"}}))
        self.assertIsNone(browser.dev_command(self.repo))
        (self.repo / "package.json").write_text(json.dumps({"scripts": {"dev": "vite"}}))
        self.assertEqual(browser.dev_command(self.repo), ["npm", "run", "dev"])
        dev = self.repo / "bin" / "dev"
        dev.parent.mkdir()
        dev.write_text("#!/bin/sh\n")
        self.assertEqual(browser.dev_command(self.repo), ["npm", "run", "dev"])  # not executable
        dev.chmod(0o755)
        self.assertEqual(browser.dev_command(self.repo), [str(dev)])
        (self.repo / ".ageha").mkdir()
        (self.repo / ".ageha" / "browser.json").write_text(json.dumps({"dev": ["make", "serve"], "port": 8080}))
        self.assertEqual(browser.dev_command(self.repo), ["make", "serve"])
        self.assertEqual(browser.dev_port(self.repo), 8080)


class ArgvTest(Base):
    def test_namespace_shape(self):  # G1
        a = browser.argv(self.repo, self.out)
        self.assertEqual(a[0], "bwrap")
        self.assertIn("--unshare-net", a)
        self.assertIn("--die-with-parent", a)
        self.assertNotIn("--share-net", a)
        self.assertEqual(float(a[-1]), tunables.value("browser_port_wait_s"))  # read outside the namespace
        self.assertIn(["--bind", str(self.out), str(self.out)], [a[i:i + 3] for i in range(len(a))])

    def test_home_is_hidden_but_for_the_read_set(self):  # G6
        home = self.root / "home"
        (home / ".ssh").mkdir(parents=True)
        (home / ".cache" / "ms-playwright").mkdir(parents=True)
        write_exec(home / ".config" / "tool" / "bin" / "node", "#!/bin/sh\n")
        (self.repo / "package.json").write_text("{}")
        env = {"HOME": str(home), "PATH": f"{home / '.config/tool/bin'}{os.pathsep}{os.environ.get('PATH', '')}"}
        with mock.patch.dict(os.environ, env):
            a = browser.argv(self.repo, self.out)
        a = a[:a.index("--")]
        self.assertNotIn("--dev-bind", a)
        binds = [(i, a[i], Path(a[i + 1])) for i, x in enumerate(a) if x in ("--bind", "--ro-bind")]
        self.assertEqual(binds[0][1:], ("--ro-bind", Path("/")))
        for target in ("/tmp", "/run", str(home)):
            t = a.index("--tmpfs", a.index(target) - 1)
            self.assertEqual(a[t + 1], target)
            for i, _, src in binds[1:]:
                if src.is_relative_to(target):
                    self.assertLess(t, i, f"--tmpfs {target} after a bind of {src}")
        self.assertEqual({src for _, kind, src in binds if kind == "--bind"}, {self.repo, self.out})
        for _, _, src in binds[1:]:
            self.assertFalse(home.is_relative_to(src), src)
            self.assertFalse(src.is_relative_to(home / ".ssh") or src.is_relative_to(home / ".config"), src)
        self.assertIn((("--ro-bind", home / ".cache" / "ms-playwright")), [(k, s) for _, k, s in binds])


    def git_worktree(self, home: Path, bare: Path) -> Path:
        """A linked worktree (outside home) of the bare repository `bare`; its git dirs are `bare` and its
        worktrees/wt admin dir."""
        env = {**os.environ, "HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t",
               "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}

        def git(*args, stdin=""):
            return subprocess.run(["git", f"--git-dir={bare}", *args], input=stdin, env=env, check=True,
                                  capture_output=True, text=True).stdout.strip()
        bare.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], env=env, check=True)
        commit = git("commit-tree", git("mktree"), "-m", "init")
        git("update-ref", "refs/heads/main", commit)
        wt = self.root / "wt"
        git("worktree", "add", "-q", str(wt), "main")
        return wt

    def test_read_paths_keep_git_dirs_and_drop_forbidden_or_missing(self):  # G6, the filter in read_paths
        home = self.root / "home"
        (home / ".cache" / "ms-playwright").mkdir(parents=True)
        for bare, kept in ((home / "src" / "proj.git", True), (home / ".config" / "proj.git", False)):
            with self.subTest(bare=str(bare)):
                wt = self.git_worktree(home, bare)
                with mock.patch.dict(os.environ, {"HOME": str(home)}):
                    paths = browser.read_paths(wt)
                git_dirs = {str(bare), str(bare / "worktrees" / "wt")}
                if kept:  # the read list: the common dir too, not only the worktree's admin dir
                    self.assertLessEqual(git_dirs, set(paths))
                else:
                    self.assertFalse(git_dirs & set(paths))
                for p in map(Path, paths):
                    self.assertTrue(p.exists(), p)
                    self.assertTrue(p.is_relative_to(home) and p != home, p)
                    self.assertFalse(p.is_relative_to(home / ".config"), p)
                self.assertNotIn(str(home / ".cargo"), paths)  # in TOOLCHAIN_READ, missing here
                subprocess.run(["git", f"--git-dir={bare}", "worktree", "remove", "--force", str(wt)], check=True,
                               env={**os.environ, "HOME": str(home)})


class LoopbackTest(Base):
    def run_loopback(self, flags: str, result=None):
        f = self.root / "flags"
        f.write_text(flags + "\n")
        log = io.StringIO()
        with mock.patch.object(browser.subprocess, "run", return_value=result) as run:
            browser._loopback(log, f)
        return run, log.getvalue()

    def test_up_is_left_alone(self):
        for flags in ("0x9", "0x1"):
            run, log = self.run_loopback(flags)
            run.assert_not_called()
            self.assertEqual(log, "")

    def test_down_runs_ip_with_its_output_captured_and_logs_a_failure(self):
        failed = subprocess.CompletedProcess([], 2, "", "RTNETLINK answers: Operation not permitted\n")
        for flags in ("0x8", "0x10"):  # 0x10: hex, IFF_UP clear
            run, log = self.run_loopback(flags, failed)
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0], ["ip", "link", "set", "lo", "up"])
            self.assertTrue(run.call_args.kwargs.get("capture_output"))  # stdout is the MCP stream
            self.assertIs(run.call_args.kwargs.get("stdin"), subprocess.DEVNULL)
            self.assertIn("Operation not permitted", log)


class InnerTest(Base):
    def test_mcp_server_starts_and_dev_server_is_stopped(self):  # G3
        port = free_port()
        rec = self.fake_dev(port)
        env = self.env()
        del env["MCP_STDIN"]  # in-process: the fake server leaves the test runner's stdin alone
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(browser.mcp_bin(), self.mcp)
            rc = browser.inner(self.repo, self.out, 60)
        self.assertEqual(rc, 0)
        args = self.args()
        self.assertEqual(args[0], str(self.mcp))  # the install `ageha setup` made, never fetched at run time
        for want in ("--headless", "--isolated", str(self.out)):
            self.assertIn(want, args)
        self.assertFalse(any("npx" in a for a in args), args)
        self.assertEqual(args[args.index("--browser") + 1], "chromium")  # G9
        self.assertNotIn("--executable-path", args)
        self.assertTrue(gone(json.loads(rec.read_text())["pid"]))

    def test_without_the_install_it_says_run_ageha_setup(self):  # G2 of the install task
        rec = self.fake_dev(free_port())
        self.mcp.unlink()
        env = self.env()
        del env["MCP_STDIN"]
        err = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), redirect_stderr(err):
            rc = browser.inner(self.repo, self.out, 60)
        self.assertEqual(rc, 1)
        self.assertIn("run ageha setup", (self.out / "dev.log").read_text())
        self.assertIn("run ageha setup", err.getvalue())
        self.assertFalse((self.root / "mcp.args").exists())
        self.assertTrue(gone(json.loads(rec.read_text())["pid"]))

    def test_the_install_is_in_the_read_set(self):
        home = self.root / "home"
        data = home / ".local" / "share"
        write_exec(data / "ageha" / "browser" / "node_modules" / ".bin" / "playwright-mcp", "#!/bin/sh\n")
        env = {"HOME": str(home)}
        with mock.patch.dict(os.environ, env):
            os.environ.pop("XDG_DATA_HOME", None)
            self.assertEqual(browser.install_dir(), data / "ageha" / "browser")
            self.assertIn(str(data / "ageha" / "browser"), browser.read_paths(self.repo))

    def run_inner(self, stdin: bytes) -> subprocess.CompletedProcess:
        a = browser.argv(self.repo, self.out)
        return subprocess.run(a[a.index("--") + 1:], cwd=self.repo, env=self.env(), input=stdin,
                              capture_output=True, timeout=60)

    def test_checkout_importable_from_any_repository(self):  # G7
        r = self.run_inner(b"")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.args()[0], str(self.mcp))

    def test_broken_config_still_starts_the_mcp_server(self):
        (self.repo / ".ageha").mkdir()
        for text in ("{not json", json.dumps({"dev": "npm run dev"})):
            (self.repo / ".ageha" / "browser.json").write_text(text)
            r = self.run_inner(b"")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(self.args()[0], str(self.mcp))
            self.assertIn("no dev server", (self.out / "dev.log").read_text())

    def test_stdin_goes_to_the_mcp_server_only(self):  # G8
        rec = self.fake_dev(free_port())
        line = b'{"jsonrpc": "2.0", "id": 1, "method": "initialize"}\n'
        r = self.run_inner(line)
        self.assertEqual(r.returncode, 0, r.stderr)
        dev = json.loads(rec.read_text())
        self.assertTrue(dev["devnull"])
        self.assertEqual((self.root / "mcp.stdin").read_bytes(), line)
        self.assertTrue(gone(dev["pid"]))


class CliTest(Base):
    def test_config_prints_mcp_json(self):  # G4
        from ageha import cli
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["browser", "config"]), 0)
        server = json.loads(out.getvalue())["mcpServers"]["playwright"]
        self.assertEqual(server["args"], ["browser", "serve"])
        self.assertTrue(server["command"].endswith("bin/ageha"))

    def test_serve_execs_the_namespace(self):
        from ageha import cli
        with mock.patch("agentkit.gitutil.toplevel", return_value=self.repo), \
                mock.patch.object(os, "execvp") as execvp:
            cli.main(["browser", "serve", "--out", str(self.out)])
        cmd, a = execvp.call_args.args
        self.assertEqual((cmd, a[0]), ("bwrap", "bwrap"))
        self.assertIn(["--bind", str(self.out), str(self.out)], [a[i:i + 3] for i in range(len(a))])
        self.assertTrue(self.out.is_dir())


class AgentAccessTest(Base):
    """environment/S6: the dev server's PATH, when the browser is available, its MCP config and tool sets."""

    def test_namespace_path_starts_with_the_toolchain(self):  # G1
        home = self.root / "home"
        ruby = home / ".local/share/rv/rubies/ruby-4.0.7"
        write_exec(ruby / "bin" / "ruby", "#!/bin/sh\n")
        (self.repo / ".ruby-version").write_text("4.0.7\n")
        (self.repo / "Gemfile").write_text("")
        with mock.patch.dict(os.environ, {"HOME": str(home), "PATH": "/usr/bin"}):
            a = browser.argv(self.repo, self.out)
        a = a[:a.index("--")]
        sets = [a[i + 2] for i, x in enumerate(a) if x == "--setenv" and a[i + 1] == "PATH"]
        self.assertEqual(sets, [f"{ruby / 'bin'}{os.pathsep}/usr/bin"])

    def test_available_needs_install_and_dev_command(self):
        with mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(self.data)}):
            self.assertFalse(browser.available(self.repo))  # no dev command
            (self.repo / "package.json").write_text(json.dumps({"scripts": {"dev": "vite"}}))
            self.assertTrue(browser.available(self.repo))
            (self.repo / ".ageha").mkdir()
            (self.repo / ".ageha" / "browser.json").write_text(json.dumps({"dev": "make serve"}))
            self.assertFalse(browser.available(self.repo))  # malformed: no browser, no error
            (self.repo / ".ageha" / "browser.json").unlink()
            self.mcp.unlink()
            self.assertFalse(browser.available(self.repo))

    def test_mcp_config_serves_this_checkout(self):
        cfg = browser.mcp_config(self.repo, self.out)
        self.assertEqual(cfg, {"mcpServers": {"playwright": {
            "command": str(browser.CHECKOUT / "bin" / "ageha"), "args": ["browser", "serve", "--out", str(self.out)]}}})

    def test_look_is_a_subset_of_operate_and_neither_runs_code(self):
        self.assertLess(set(browser.LOOK), set(browser.OPERATE))
        for t in browser.OPERATE:
            self.assertTrue(t.startswith("mcp__playwright__browser_"), t)
        for bad in ("browser_evaluate", "browser_file_upload", "browser_run_code"):
            self.assertNotIn(f"mcp__playwright__{bad}", browser.OPERATE)
        for t in ("browser_click", "browser_type", "browser_fill_form", "browser_press_key", "browser_select_option",
                  "browser_hover", "browser_drag", "browser_handle_dialog"):
            self.assertNotIn(f"mcp__playwright__{t}", browser.LOOK)


if __name__ == "__main__":
    unittest.main()
