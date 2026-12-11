"""The ageha subcommands hygiene accepts in docs and memory are exactly those the CLI documents.

hygiene.json was kept by hand and missed `recheck` and `models`; a memory note naming `ageha recheck` then
failed the hygiene check (2026-12-09).
"""

import io
import json
import re
import sys
import tempfile
import unittest
import warnings
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


class CliSurfaceTest(unittest.TestCase):
    def test_hygiene_knows_every_documented_ageha_subcommand(self):
        from ageha import cli
        documented = {c for m in re.finditer(r"^  ageha ([a-z|]+)", cli.__doc__, re.M) for c in m.group(1).split("|")}
        listed = set(json.loads((ROOT / "hygiene.json").read_text())["subcommands"]["ageha"])
        self.assertEqual(listed, documented)


USAGE_WITHOUT_SPEC = (
    "ageha run needs a spec file: ageha run SPEC.md [-C DIR] [--base BRANCH] [--mode local|remote]\n"
    "A spec is Markdown with front matter (title, allowed_paths) and Goal / Input domain / Out of scope sections.\n"
    "How to write one: skills/agent-task/SKILL.md (usually the orchestrator writes it and runs this for you).\n"
)


class RunWithoutSpecTest(unittest.TestCase):
    """`run` without a spec path says how to call it; no task is created and Rex is not touched."""

    def setUp(self):
        from agentkit import cli, rexui, store, task
        self.cli = cli
        self.tmp = tempfile.TemporaryDirectory()
        self.store, self._root = store, store.ROOT
        store.ROOT = Path(self.tmp.name) / "state"
        self._run = mock.patch.object(task, "run", side_effect=AssertionError("task.run was called"))
        self._tab = mock.patch.object(rexui, "run_in_background", side_effect=AssertionError("rexui.run_in_background was called"))
        self._run.start()
        self._tab.start()

    def tearDown(self):
        self._tab.stop()
        self._run.stop()
        self.store.ROOT = self._root
        self.tmp.cleanup()

    def main(self, *argv):
        err = io.StringIO()
        with warnings.catch_warnings():
            # An unclosed socket left by another test can be reclaimed by the GC inside this window and emit a
            # ResourceWarning to stderr; that is not what `run` writes, so keep the capture to `run`'s output
            warnings.filterwarnings("ignore", category=ResourceWarning)
            with redirect_stderr(err):
                rc = self.cli.main(list(argv))
        return rc, err.getvalue()

    def no_tasks_created(self):
        self.assertFalse((self.store.ROOT / "tasks").exists())

    def test_run_without_spec_says_how_to_call_it(self):
        for argv in ((), ("-C", "/tmp"), ("--base", "main"), ("--mode", "local")):
            with self.subTest(argv=argv):
                rc, err = self.main("run", *argv)
                self.assertEqual(rc, 2)  # a return, not a SystemExit from argparse
                self.assertEqual(err, USAGE_WITHOUT_SPEC)  # exactly the three lines
                self.no_tasks_created()

    def test_run_with_missing_spec_file_still_reports_invalid_spec(self):
        rc, err = self.main("run", "/nonexistent/spec.md")
        self.assertEqual(rc, 2)
        self.assertIn("invalid spec", err)
        self.assertNotIn("needs a spec file", err)
        self.no_tasks_created()


if __name__ == "__main__":
    unittest.main()
