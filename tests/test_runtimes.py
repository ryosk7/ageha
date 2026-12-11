"""Runtime read-only enforcement and claude-code settings/environment (agentkit/runtimes.py)."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from agentkit import registry, runtimes  # noqa: E402


class ReadOnlyRuntimeTest(unittest.TestCase):
    def _make_fake(self, root: Path) -> tuple[Path, Path, Path]:
        argv_f, env_f = root / "argv.json", root / "env.json"
        fake = root / "fake-claude"
        fake.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            f"Path({str(argv_f)!r}).write_text(json.dumps(sys.argv[1:]))\n"
            f"Path({str(env_f)!r}).write_text(json.dumps(dict(os.environ)))\n"
            "print(json.dumps({'type': 'result', 'is_error': False, 'session_id': 's1', 'result': 'ok'}))\n"
        )
        fake.chmod(0o755)
        return fake, argv_f, env_f

    def test_read_only_set_contains_only_claude_code(self):
        self.assertEqual(runtimes.READ_ONLY, {"claude-code"})
        self.assertNotIn("codex-cli", runtimes.READ_ONLY)
        self.assertNotIn("agy-cli", runtimes.READ_ONLY)

    def test_claude_code_read_confines_reads_disables_hooks_and_strips_add_dir_claude_md_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            fake, argv_f, env_f = self._make_fake(t)
            model = registry._model("m", {"runtime": "claude-code", "command": str(fake)})
            env_patch = {"AGEHA_FACTS_DIR": str(t / "facts"),
                         "CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD": "1"}
            with mock.patch.dict(os.environ, env_patch):
                runtimes.call(model, runtimes.Request("hi", t, t / "read.log", access="read"))
            argv = json.loads(argv_f.read_text())
            env = json.loads(env_f.read_text())
            self.assertEqual(argv[argv.index("--tools") + 1], "Read,Grep,Glob")
            self.assertEqual(argv[argv.index("--allowedTools") + 1], "Read,Grep,Glob")
            cfg = json.loads(argv[argv.index("--settings") + 1])
            self.assertNotIn("sandbox", cfg)
            self.assertIs(cfg["disableAllHooks"], True)
            self.assertIs(cfg["permissions"]["blockReadsOutsideWorkingDirectories"], True)
            deny = cfg["permissions"]["deny"]
            for p in runtimes.SECRET_PATHS:
                self.assertIn(f"Read({p})", deny)
                self.assertIn(f"Edit({p})", deny)
            self.assertNotIn("CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD", env)

            # probe and edit remain unchanged (sandbox present, no disableAllHooks, env preserved)
            for access in ("probe", "edit"):
                with self.subTest(access=access), mock.patch.dict(os.environ, env_patch):
                    runtimes.call(model, runtimes.Request("hi", t, t / f"{access}.log", access=access))
                argv2 = json.loads(argv_f.read_text())
                env2 = json.loads(env_f.read_text())
                cfg2 = json.loads(argv2[argv2.index("--settings") + 1])
                self.assertIn("sandbox", cfg2)
                self.assertNotIn("disableAllHooks", cfg2)
                self.assertEqual(env2.get("CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD"), "1")


if __name__ == "__main__":
    unittest.main()
