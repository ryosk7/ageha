"""Launcher venv bootstrap tests: bare Python, absent venv, terminal chat, C4 inherited flag, C5 other Python."""

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

from agentkit import langgraph_env  # noqa: E402

BIN_AGEHA = ROOT / "bin" / "ageha"
BIN_AGENT_TASK = ROOT / "bin" / "agent-task"
EXPECTED_MISSING_MSG = "run `ageha setup` first"


def _write_fake_venv(venv_dir: Path, log_file: Path, *, compete_child: bool = False) -> Path:
    py = venv_dir / "bin" / "python"
    py.parent.mkdir(parents=True, exist_ok=True)
    # Use the current test interpreter inside the script only to append a JSON line of argv safely.
    child_snippet = ""
    if compete_child:
        child_snippet = (
            f'for a in "$@"; do\n'
            f'  if [ "$a" = "compete" ]; then\n'
            f'    export AGEHA_IN_VENV=1\n'
            f'    "{BIN_AGENT_TASK}" run x\n'
            f'    exit $?\n'
            f'  fi\n'
            f'done\n'
        )
    py.write_text(
        "#!/bin/sh\n"
        f'"{sys.executable}" -I -c \'import json, sys; open(sys.argv[1], "a").write(json.dumps(sys.argv[2:]) + "\\n")\' '
        f'"{log_file}" "$@"\n'
        + child_snippet
        + "exit 0\n"
    )
    py.chmod(0o755)
    return py


class LauncherBootstrapTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._bare_tmp = tempfile.TemporaryDirectory()
        cls.bare_venv = Path(cls._bare_tmp.name) / "bare"
        subprocess.run(["python3", "-m", "venv", "--without-pip", str(cls.bare_venv)], check=True)
        cls.bare_bin = cls.bare_venv / "bin"
        cls.bare_py = cls.bare_bin / "python3"
        # Confirm the bare Python has neither langgraph nor yaml.
        probe = subprocess.run(
            [str(cls.bare_py), "-I", "-c",
             "import importlib.util as u; assert u.find_spec('langgraph') is None; assert u.find_spec('yaml') is None"],
            capture_output=True, text=True,
        )
        assert probe.returncode == 0, f"bare python unexpectedly has packages: {probe.stderr}"

    @classmethod
    def tearDownClass(cls):
        cls._bare_tmp.cleanup()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.fake_venv = self.base / "venv"
        self.log_file = self.base / "invocations.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def _env(self, *, path_head: Path, venv: Path, extra: dict | None = None) -> dict:
        env = {k: v for k, v in os.environ.items() if k not in ("AGEHA_IN_VENV", "AGEHA_VENV")}
        env["PATH"] = f"{path_head}:{env.get('PATH', '')}"
        env["AGEHA_VENV"] = str(venv)
        if extra:
            env.update(extra)
        return env

    def _invocations(self) -> list[list[str]]:
        if not self.log_file.is_file():
            return []
        return [json.loads(line) for line in self.log_file.read_text().splitlines() if line.strip()]

    def test_bare_python_reexecs_pipeline_commands_under_fake_venv(self):
        _write_fake_venv(self.fake_venv, self.log_file)
        env = self._env(path_head=self.bare_bin, venv=self.fake_venv)
        cases = [
            (BIN_AGENT_TASK, ["run", "x"], "agentkit.cli"),
            (BIN_AGENT_TASK, ["resume", "x"], "agentkit.cli"),
            (BIN_AGENT_TASK, ["approve", "x"], "agentkit.cli"),
            (BIN_AGEHA, ["run", "x"], "ageha.cli"),
            (BIN_AGEHA, ["approve", "x"], "ageha.cli"),
            (BIN_AGEHA, ["recheck", "x"], "ageha.cli"),
        ]
        for launcher, args, entry in cases:
            with self.subTest(launcher=launcher.name, args=args):
                self.log_file.unlink(missing_ok=True)
                p = subprocess.run([str(launcher), *args], capture_output=True, text=True, env=env)
                self.assertEqual(p.returncode, 0, p.stderr)
                recorded = self._invocations()
                self.assertEqual(len(recorded), 1, recorded)
                argv = recorded[0]
                self.assertEqual(argv[:2], ["-I", "-c"])
                self.assertIn(entry, argv[2])
                self.assertIn("reexeced=True", argv[2])
                self.assertEqual(argv[4:], args)

    def test_bare_python_with_absent_venv_stops_without_traceback(self):
        missing = self.base / "missing-venv"
        env = self._env(path_head=self.bare_bin, venv=missing)
        cases = [
            (BIN_AGENT_TASK, ["run", "x"]),
            (BIN_AGENT_TASK, ["approve", "x"]),
            (BIN_AGEHA, ["run", "x"]),
            (BIN_AGEHA, ["approve", "x"]),
            (BIN_AGEHA, ["recheck", "x"]),
        ]
        for launcher, args in cases:
            with self.subTest(launcher=launcher.name, args=args):
                p = subprocess.run([str(launcher), *args], capture_output=True, text=True, env=env)
                self.assertEqual(p.returncode, 1, p.stderr)
                self.assertIn(EXPECTED_MISSING_MSG, p.stderr)
                self.assertNotIn("Traceback", p.stderr)

    def test_c4_inherited_ageha_in_venv_flag_does_not_bypass_reexec(self):
        _write_fake_venv(self.fake_venv, self.log_file)
        env = self._env(path_head=self.bare_bin, venv=self.fake_venv, extra={"AGEHA_IN_VENV": "1"})
        for launcher, args, entry in (
            (BIN_AGENT_TASK, ["run", "x"], "agentkit.cli"),
            (BIN_AGEHA, ["run", "x"], "ageha.cli"),
        ):
            with self.subTest(launcher=launcher.name):
                self.log_file.unlink(missing_ok=True)
                p = subprocess.run([str(launcher), *args], capture_output=True, text=True, env=env)
                self.assertEqual(p.returncode, 0, p.stderr)
                recorded = self._invocations()
                self.assertEqual(len(recorded), 1, recorded)
                self.assertIn(entry, recorded[0][2])
                self.assertEqual(recorded[0][4:], args)

    def test_c4_compete_parent_child_path_both_reexec_under_venv(self):
        _write_fake_venv(self.fake_venv, self.log_file, compete_child=True)
        env = self._env(path_head=self.bare_bin, venv=self.fake_venv)
        p = subprocess.run([str(BIN_AGEHA), "compete", "SPEC.md"], capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        recorded = self._invocations()
        self.assertEqual(len(recorded), 2, recorded)
        self.assertIn("ageha.cli", recorded[0][2])
        self.assertEqual(recorded[0][4:], ["compete", "SPEC.md"])
        self.assertIn("agentkit.cli", recorded[1][2])
        self.assertEqual(recorded[1][4:], ["run", "x"])

    def test_c5_other_python_with_langgraph_and_yaml_still_reexecs_under_venv(self):
        self.assertIsNotNone(importlib.util.find_spec("langgraph"))
        self.assertIsNotNone(importlib.util.find_spec("yaml"))
        _write_fake_venv(self.fake_venv, self.log_file)
        # Put sys.executable's directory (the test venv, which has both packages) first on PATH,
        # while AGEHA_VENV points at a different fake venv.
        env = self._env(path_head=Path(sys.executable).parent, venv=self.fake_venv)
        p = subprocess.run([str(BIN_AGENT_TASK), "run", "x"], capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        recorded = self._invocations()
        self.assertEqual(len(recorded), 1, recorded)
        self.assertIn("agentkit.cli", recorded[0][2])
        self.assertEqual(recorded[0][4:], ["run", "x"])

    def test_direct_bootstrap_terminal_chat_vs_non_terminal_and_non_pipeline_commands(self):
        fake_py = _write_fake_venv(self.fake_venv, self.log_file)
        clean_env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}

        # Terminal + CLAUDECODE unset + empty ageha argv -> re-execs when venv present
        with mock.patch.dict(os.environ, {**clean_env, "AGEHA_VENV": str(self.fake_venv)}, clear=True), \
                mock.patch.object(sys.stdin, "isatty", return_value=True), \
                mock.patch.object(sys.stdout, "isatty", return_value=True), \
                mock.patch.object(os, "execv") as execv:
            langgraph_env.bootstrap("ageha.cli", [])
        execv.assert_called_once()
        self.assertEqual(execv.call_args.args[0], str(fake_py))
        self.assertIn("ageha.cli", execv.call_args.args[1][3])

        # Terminal + CLAUDECODE unset + empty ageha argv + venv absent -> exits 1 with message
        err = io.StringIO()
        with mock.patch.dict(os.environ, {**clean_env, "AGEHA_VENV": str(self.base / "absent")}, clear=True), \
                mock.patch.object(sys.stdin, "isatty", return_value=True), \
                mock.patch.object(sys.stdout, "isatty", return_value=True), \
                mock.patch.object(os, "execv", side_effect=AssertionError("execv should not run")), \
                redirect_stderr(err):
            with self.assertRaises(SystemExit) as cm:
                langgraph_env.bootstrap("ageha.cli", [])
        self.assertEqual(cm.exception.code, 1)
        self.assertIn(EXPECTED_MISSING_MSG, err.getvalue())

        # Non-terminal (or CLAUDECODE present): empty ageha argv is left alone
        for stdin_tty, stdout_tty, claudecode in (
            (False, False, None),
            (True, False, None),
            (False, True, None),
            (True, True, ""),
            (True, True, "1"),
        ):
            env = {**clean_env, "AGEHA_VENV": str(self.base / "absent")}
            if claudecode is not None:
                env["CLAUDECODE"] = claudecode
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(sys.stdin, "isatty", return_value=stdin_tty), \
                    mock.patch.object(sys.stdout, "isatty", return_value=stdout_tty), \
                    mock.patch.object(os, "execv", side_effect=AssertionError("execv should not run")):
                langgraph_env.bootstrap("ageha.cli", [])

        # Non-pipeline commands (status, setup) are left alone in both terminal and non-terminal modes
        for tty in (True, False):
            for cmd in (["status"], ["setup"], ["config"], ["eval"]):
                with mock.patch.dict(os.environ, {**clean_env, "AGEHA_VENV": str(self.base / "absent")}, clear=True), \
                        mock.patch.object(sys.stdin, "isatty", return_value=tty), \
                        mock.patch.object(sys.stdout, "isatty", return_value=tty), \
                        mock.patch.object(os, "execv", side_effect=AssertionError("execv should not run")):
                    langgraph_env.bootstrap("ageha.cli", cmd)

    def test_in_venv_returns_without_reexec_and_reexeced_outside_venv_stops_without_loop(self):
        # Running inside the venv `make verify` uses: AGEHA_VENV == sys.prefix -> returns without execv
        with mock.patch.dict(os.environ, {"AGEHA_VENV": sys.prefix}), \
                mock.patch.object(os, "execv", side_effect=AssertionError("execv should not run")):
            langgraph_env.bootstrap("agentkit.cli", ["run", "x"])

        # reexeced=True while sys.prefix != AGEHA_VENV (even if fake venv exists) -> stops with exit 1, no loop
        _write_fake_venv(self.fake_venv, self.log_file)
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"AGEHA_VENV": str(self.fake_venv)}), \
                mock.patch.object(os, "execv", side_effect=AssertionError("execv loop")), \
                redirect_stderr(err):
            with self.assertRaises(SystemExit) as cm:
                langgraph_env.bootstrap("agentkit.cli", ["run", "x"], reexeced=True)
        self.assertEqual(cm.exception.code, 1)
        self.assertIn(EXPECTED_MISSING_MSG, err.getvalue())

        # Broken venv (sys.prefix == AGEHA_VENV, but langgraph spec missing) -> stops with exit 1
        err2 = io.StringIO()
        with mock.patch.dict(os.environ, {"AGEHA_VENV": sys.prefix}), \
                mock.patch.object(importlib.util, "find_spec", return_value=None), \
                mock.patch.object(os, "execv", side_effect=AssertionError("execv should not run")), \
                redirect_stderr(err2):
            with self.assertRaises(SystemExit) as cm2:
                langgraph_env.bootstrap("agentkit.cli", ["run", "x"])
        self.assertEqual(cm2.exception.code, 1)
        self.assertIn(EXPECTED_MISSING_MSG, err2.getvalue())


if __name__ == "__main__":
    unittest.main()
