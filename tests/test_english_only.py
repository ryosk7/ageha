"""Everything in the repository is English (AGENTS.md).

Japanese text in a tracked file fails the test, naming every file and line. Allowed are only the files that need
Japanese as data or detect it (ALLOWED below).
"""

import re
import subprocess
import tempfile
import unittest
from fnmatch import fnmatch
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
JAPANESE = re.compile("[぀-ヿ㐀-䶿一-鿿＀-￯]")
ALLOWED = (
    "tests/*",                    # fixtures and assertions quote Japanese reports and prompts as data
    "hooks/test_*.py",            # hook tests feed Japanese text to the gates
    "hooks/japanese_gate.py",     # detects Japanese in reports; may hold literals
    "hooks/agent_marker_gate.py",  # works with the Japanese gate on agent-to-agent text; may hold literals
    "hooks/agy_adapter.py",       # runs the Japanese gate under another CLI; may hold literals
)


def tracked(root: Path) -> list[str]:
    """Tracked files of root; a failing git fails the check (an unlisted tree is not an English one)."""
    r = subprocess.run(["git", "-C", str(root), "ls-files"], capture_output=True, text=True)
    if r.returncode != 0:
        raise AssertionError(f"git ls-files failed in {root}: {r.stderr.strip()}")
    return r.stdout.splitlines()


def japanese_lines(root: Path) -> list[str]:
    """Return 'path:line: text' for every Japanese line in a tracked file outside ALLOWED."""
    files = tracked(root)
    if not files:
        raise AssertionError(f"git ls-files listed no files in {root}")
    hits = []
    for rel in files:
        if any(fnmatch(rel, pat) for pat in ALLOWED):
            continue
        try:
            text = (root / rel).read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue  # binary files; tracked paths deleted or replaced in the working tree
        for n, line in enumerate(text.splitlines(), 1):
            if JAPANESE.search(line):
                hits.append(f"{rel}:{n}: {line.strip()[:120]}")
    return hits


class EnglishOnlyTest(unittest.TestCase):
    def test_repository_is_english(self):
        hits = japanese_lines(ROOT)
        self.assertEqual(hits, [], "Japanese text in tracked files (the repository is English):\n"
                         + "\n".join(hits))

    def test_japanese_line_outside_allow_list_is_named(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            (root / "docs").mkdir()
            (root / "docs" / "note.md").write_text("English line\n日本語の行\n", encoding="utf-8")
            (root / "tests").mkdir()
            (root / "tests" / "fixture.txt").write_text("日本語\n", encoding="utf-8")
            (root / "blob.bin").write_bytes(b"\xff\xfe\x00")
            subprocess.run(["git", "-C", str(root), "add", "."], check=True)
            hits = japanese_lines(root)
        self.assertEqual(len(hits), 1, hits)
        self.assertTrue(hits[0].startswith("docs/note.md:2: "), hits)

    def test_empty_listing_does_not_pass(self):
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(["git", "init", "-q", d], check=True)
            with self.assertRaisesRegex(AssertionError, "listed no files"):
                japanese_lines(Path(d))

    def test_failing_git_fails_with_its_error(self):
        with tempfile.TemporaryDirectory() as d:  # not a git repository
            with self.assertRaisesRegex(AssertionError, "git ls-files failed .*not a git repository"):
                japanese_lines(Path(d))


if __name__ == "__main__":
    unittest.main()
