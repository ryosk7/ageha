"""The remote merge gate reuses the open pull request of the task's branch instead of creating a second one."""

import json
import subprocess
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from test_task import AGENT_TASK, RepoFixture  # noqa: E402

EXISTING = "https://github.com/o/r/pull/7"


class PrReuseTest(RepoFixture):
    """GitHub flow against a local bare 'origin' and the fake gh (same setup as test_task.GithubModeTest)."""

    def setUp(self):
        super().setUp()
        self.origin = Path(self.tmp.name) / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True, env=self.env)
        self.git("remote", "add", "origin", str(self.origin))
        self.git("push", "-q", "origin", "main")
        self.ghdir = Path(self.tmp.name) / "ghbin"
        self.ghdir.mkdir()
        (self.ghdir / "gh").symlink_to(HERE / "fake_gh.sh")
        self.env["PATH"] = f"{self.ghdir}:{self.env['PATH']}"
        self.env["FAKE_GH_CHECKS"] = "pass"
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")

    def run_gh(self):
        p = subprocess.run([str(AGENT_TASK), "run", "-C", str(self.repo), "--mode", "remote", str(self.spec)],
                           capture_output=True, text=True, env=self.env)
        return p.returncode, json.loads(p.stdout[p.stdout.index("{\n"):])

    def gh_lines(self):
        return (self.fake / "gh.log").read_text().splitlines()

    def test_open_pr_of_branch_is_reused(self):  # G1
        self.env["FAKE_GH_EXISTING"] = EXISTING
        rc, r = self.run_gh()
        self.assertEqual((rc, r["status"]), (0, "merged"), r)
        self.assertEqual(r["pr"], EXISTING)
        lines = self.gh_lines()
        self.assertFalse([ln for ln in lines if ln.startswith("pr create")], lines)
        listed = [ln for ln in lines if ln.startswith("pr list")]
        self.assertEqual(len(listed), 1, lines)
        self.assertIn("--base main", listed[0])
        self.assertIn(f"pr merge {EXISTING}", "\n".join(lines))

    def test_no_open_pr_creates_one(self):  # G2
        rc, r = self.run_gh()
        self.assertEqual((rc, r["status"]), (0, "merged"), r)
        self.assertEqual(r["pr"], "https://github.com/o/r/pull/1")
        lines = self.gh_lines()
        self.assertEqual(len([ln for ln in lines if ln.startswith("pr create")]), 1, lines)

    def test_failing_pr_list_falls_back_to_create(self):  # G3
        (self.ghdir / "gh").unlink()
        wrapper = self.ghdir / "gh"
        wrapper.write_text(f'#!/bin/sh\nif [ "$1 $2" = "pr list" ]; then echo "$*" >> "$FAKE_DIR/gh.log"; '
                           f'echo boom >&2; echo {EXISTING}; exit 1; fi\nexec {HERE / "fake_gh.sh"} "$@"\n')
        wrapper.chmod(0o755)
        rc, r = self.run_gh()
        self.assertEqual((rc, r["status"]), (0, "merged"), r)
        self.assertEqual(r["pr"], "https://github.com/o/r/pull/1")
        lines = self.gh_lines()
        self.assertTrue([ln for ln in lines if ln.startswith("pr list")], lines)
        self.assertEqual(len([ln for ln in lines if ln.startswith("pr create")]), 1, lines)


if __name__ == "__main__":
    unittest.main()
