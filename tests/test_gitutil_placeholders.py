"""The sandbox placeholders the implementer's OS sandbox creates as empty dotfiles (agentkit/gitutil.py
SANDBOX_PLACEHOLDERS) stay out of every round. stage_all stages exactly as `git add -A` does, then takes a
placeholder back out of the index only when the add newly added it as the empty blob, so the commit holds only
the implementer's real change; a placeholder that HEAD tracks, or that is staged with any content, is committed
exactly as before (a file with content is the person's file, never a sandbox placeholder)."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from agentkit import gitutil  # noqa: E402

# The exact paths the spec requires. This is an independent copy: the tests build their fixtures and their
# assertions from it, and one test pins the tuple against it, so a missing (or extra) entry in
# gitutil.SANDBOX_PLACEHOLDERS fails the tests instead of silently dropping the path from them.
EXPECTED_PLACEHOLDERS = (
    ".bash_profile", ".bashrc", ".profile", ".zshrc", ".zprofile",
    ".gitconfig", ".gitmodules", ".ripgreprc", ".mcp.json", ".idea", ".vscode",
    ".claude/agents", ".claude/commands", ".claude/hooks", ".claude/launch.json", ".claude/loop.md",
    ".claude/output-styles", ".claude/routines", ".claude/scheduled_tasks.json",
    ".claude/settings.json", ".claude/settings.local.json", ".claude/skills", ".claude/workflows",
)

# The placeholders the sandbox creates as directories; the rest of EXPECTED_PLACEHOLDERS are files.
DIR_PLACEHOLDERS = (".idea", ".vscode", ".claude/agents", ".claude/commands", ".claude/hooks",
                    ".claude/output-styles", ".claude/routines", ".claude/skills", ".claude/workflows")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {
            "AGEHA_SETTINGS_DIR": str(self.base / "cfg"),
            "AGEHA_MODELS_OVERLAY": str(self.base / "models.local.json"),  # does not exist
            "AGEHA_REGISTRY": str(HERE / "models.test.json"),
            "GIT_CONFIG_GLOBAL": "/dev/null",
        })
        self.env.start()
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "t")
        self.git("config", "user.email", "t@t")
        (self.repo / "calc.py").write_text("x = 1\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "init")

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def git(self, *args, check=True):
        return gitutil.git(self.repo, *args, check=check)

    def make_placeholders_empty(self):
        """Every name in the spec's list, untracked and empty: 0-byte files, empty directories. No
        .gitattributes, no filter configuration: a 0-byte file is what `git add` stages as the empty blob."""
        for name in EXPECTED_PLACEHOLDERS:
            p = self.repo / name
            p.parent.mkdir(parents=True, exist_ok=True)
            if name in DIR_PLACEHOLDERS:
                p.mkdir()
            else:
                p.write_bytes(b"")

    def committed_files(self):
        return {l for l in self.git("show", "--name-only", "--format=", "HEAD").splitlines() if l}


class StageAllTest(Base):
    def test_tuple_is_exactly_the_specified_paths(self):
        self.assertEqual(sorted(gitutil.SANDBOX_PLACEHOLDERS), sorted(EXPECTED_PLACEHOLDERS))

    def test_g1_empty_placeholders_never_committed(self):
        self.make_placeholders_empty()
        (self.repo / "calc.py").write_text("x = 2\n")
        self.assertTrue(gitutil.commit_all(self.repo, "the real change"))
        self.assertEqual(self.committed_files(), {"calc.py"})
        # unstaged, not deleted: the placeholders are still there on disk
        for name in EXPECTED_PLACEHOLDERS:
            self.assertTrue((self.repo / name).exists(), name)

    def test_g2_placeholder_with_content_is_committed(self):
        (self.repo / ".gitmodules").write_text('[submodule "s"]\n\tpath = s\n')
        (self.repo / ".claude").mkdir()
        (self.repo / ".claude" / "settings.json").write_text('{"a": 1}\n')
        self.assertTrue(gitutil.commit_all(self.repo, "placeholder with content"))
        self.assertEqual(self.committed_files(), {".gitmodules", ".claude/settings.json"})

    def test_g3_tracked_placeholder_change_is_committed(self):
        (self.repo / ".bashrc").write_text("line1\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "bashrc")
        (self.repo / ".bashrc").write_text("line2\n")
        self.assertTrue(gitutil.commit_all(self.repo, "change bashrc"))
        self.assertEqual(self.committed_files(), {".bashrc"})
        self.assertEqual(self.git("show", "HEAD:.bashrc"), "line2")  # git() strips the trailing newline
