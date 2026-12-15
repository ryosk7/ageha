"""The OS sandbox is the boundary for the implementer's commands (roadmap environment/S4, D-0067): Bash is allowed
with no prefix, a short deny list stays refused, and the sandbox settings still confine every command."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentkit import registry, runtimes  # noqa: E402


class SandboxBoundaryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cwd = Path(self.tmp.name)
        self.model = registry._model("m", {"runtime": "claude-code", "command": "claude"})

    def tearDown(self):
        self.tmp.cleanup()

    def args(self, access: str, mode: str = "acceptEdits") -> list[str]:
        req = runtimes.Request("hi", self.cwd, self.cwd / "log.txt", access=access)
        return runtimes._claude_code_args(self.model, req, mode)

    def test_g1_edit_allows_any_command_and_denies_the_list(self):
        self.assertEqual(runtimes.EDIT_ALLOWED, ("Read", "Edit", "Write", "Glob", "Grep", "Bash"))
        for mode in ("acceptEdits", "dontAsk"):  # headless and the pane build their flags the same way
            with self.subTest(mode=mode):
                argv = self.args("edit", mode)
                self.assertEqual(argv[argv.index("--allowedTools") + 1], "Read,Edit,Write,Glob,Grep,Bash")
                denied = argv[argv.index("--disallowedTools") + 1].split(",")
                for rule in ("Bash(git push*)", "Bash(git remote*)", "Bash(git config*)", "Bash(git credential*)",
                             "Bash(sudo*)", "Bash(su *)", "Bash(ssh *)", "Bash(scp *)", *runtimes.EDIT_DENIED):
                    self.assertIn(rule, denied)

    def test_g1_read_and_probe_flags_are_unchanged(self):
        for access, tools in (("read", "Read,Grep,Glob"), ("probe", "Bash,Read,Grep,Glob")):
            with self.subTest(access=access):
                argv = self.args(access)
                self.assertNotIn("--disallowedTools", argv)
                self.assertNotIn("--permission-mode", argv)
                self.assertEqual(argv[argv.index("--tools") + 1], tools)
                self.assertEqual(argv[argv.index("--allowedTools") + 1], tools)

    def test_g2_sandbox_still_confines_and_auto_allows_bash(self):
        for access in ("edit", "probe"):
            with self.subTest(access=access):
                argv = self.args(access)
                box = json.loads(argv[argv.index("--settings") + 1])["sandbox"]
                self.assertIs(box["enabled"], True)
                self.assertIs(box["failIfUnavailable"], True)
                self.assertIs(box["allowUnsandboxedCommands"], False)
                self.assertEqual(box["network"]["allowedDomains"], [])
                self.assertIs(box["autoAllowBashIfSandboxed"], True)
        settings = json.loads(self.args("read")[self.args("read").index("--settings") + 1])
        self.assertNotIn("sandbox", settings)


if __name__ == "__main__":
    unittest.main()
