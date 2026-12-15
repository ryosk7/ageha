"""Parallel extra reviewers add and remove their worktrees one at a time (git's worktree lock), and still review
in parallel."""

import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from agentkit import agents, reviewers  # noqa: E402
from agentkit.registry import Model  # noqa: E402

REAL_RUN = subprocess.run
VALID = {"verdict": "approve", "findings": [], "previous": []}


def make_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir()
    env = {**os.environ, "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@e",
           "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@e"}
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True, env=env)
    (repo / "a.txt").write_text("x\n")
    subprocess.run(["git", "add", "a.txt"], cwd=repo, check=True, env=env)
    subprocess.run(["git", "commit", "-qm", "c1"], cwd=repo, check=True, env=env)
    return repo


class WorktreeLockTest(unittest.TestCase):
    def test_parallel_reviewers_never_overlap_worktree_changes_and_still_review_in_parallel(self):
        models = [Model(name=f"r{i}", runtime="claude-code", family=f"f{i}") for i in range(6)]
        guard = threading.Lock()
        active = [0]
        overlapping_git = []
        spans: list[tuple[float, float]] = []

        def run(cmd, *args, **kwargs):
            if "worktree" not in cmd:
                return REAL_RUN(cmd, *args, **kwargs)
            with guard:
                active[0] += 1
                if active[0] > 1:
                    overlapping_git.append(list(cmd))
            try:
                time.sleep(0.01)  # widens the window in which an unserialized call would overlap
                return REAL_RUN(cmd, *args, **kwargs)
            finally:
                with guard:
                    active[0] -= 1

        def review(model, copy, *args, **kwargs):
            start = time.monotonic()
            time.sleep(0.05)
            with guard:
                spans.append((start, time.monotonic()))
            return VALID

        with tempfile.TemporaryDirectory() as tmp:
            repo = make_repo(Path(tmp))
            with mock.patch.object(reviewers.subprocess, "run", run), \
                    mock.patch.object(agents, "review_code", side_effect=review):
                for i in range(20):
                    with self.subTest(run=i):
                        out = reviewers.review_extra(models, repo, "prompt", Path(tmp) / "logs", 1,
                                                     Path(tmp) / "scratch")
                        self.assertEqual(out, {m.name: VALID for m in models})
            listed = REAL_RUN(["git", "-C", str(repo), "worktree", "list", "--porcelain"],
                              check=True, capture_output=True, text=True).stdout
        self.assertEqual(overlapping_git, [])
        self.assertEqual(listed.count("worktree "), 1)  # every reviewer's worktree was removed
        spans.sort()
        self.assertTrue(any(b[0] < a[1] for a, b in zip(spans, spans[1:])), "no two reviews overlapped in time")


if __name__ == "__main__":
    unittest.main()
