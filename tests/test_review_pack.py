"""A local reviewer (egress False) gets the diff and the changed functions packed into its prompt
(agentkit/codepack.changed, codepack.for_reviewer); a model with egress never does."""

import contextlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from agentkit import agents, codepack, fit, registry, replay, reviewers, task  # noqa: E402

APPROVE = {"verdict": "approve", "findings": [], "previous": []}
HEADER = "\n\nThe diff and the changed functions, packed for you (read more only where needed):\n"

BEFORE = '''import os


def f(x):
    a = 1
    return x + a


def h():
    return "untouched"
'''

AFTER = '''import os


def f(x):
    a = 2
    return x + a


def h():
    return "untouched"


def g():
    return "new"
'''


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


def model(name: str, **profile):
    return registry._model(name, {"runtime": "claude-code", **profile})


class Repo(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        env = mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": str(self.root / "facts"),
                                           "AGEHA_MODELS_OVERLAY": str(self.root / "models.local.json")})
        env.start()
        self.addCleanup(env.stop)
        (self.root / "models.local.json").write_text("{}")
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.email", "t@example.com")
        git(self.repo, "config", "user.name", "t")
        (self.repo / "m.py").write_text(BEFORE)
        git(self.repo, "add", "m.py")
        git(self.repo, "commit", "-qm", "base")
        self.base = git(self.repo, "rev-parse", "HEAD")
        (self.repo / "m.py").write_text(AFTER)
        git(self.repo, "commit", "-qam", "change")


class ChangedTest(Repo):
    def test_g1_diff_and_touched_functions_only(self):
        out = codepack.changed(self.repo, self.base, 100000)
        diff = git(self.repo, "diff", f"{self.base}...HEAD")
        self.assertTrue(out.startswith(diff))
        self.assertIn('### m.py: f\ndef f(x):\n    a = 2\n    return x + a', out)
        self.assertIn('### m.py: g\ndef g():\n    return "new"', out)
        self.assertNotIn("### m.py: h", out)
        self.assertNotIn("truncated", out)

    def test_g2_limit_cuts_at_a_definition_boundary(self):
        full = codepack.changed(self.repo, self.base, 100000)
        limit = full.index("### m.py: g") - 1  # f fits, g does not
        out = codepack.changed(self.repo, self.base, limit)
        self.assertIn("### m.py: f\ndef f(x):\n    a = 2\n    return x + a\n\n(truncated: 1 more definitions)", out)
        self.assertNotIn("### m.py: g", out)
        self.assertTrue(out.endswith("(truncated: 1 more definitions)"))
        diff_only = codepack.changed(self.repo, self.base, len(git(self.repo, "diff", f"{self.base}...HEAD")) + 1)
        self.assertTrue(diff_only.endswith("(truncated: 2 more definitions)"))
        self.assertNotIn("### m.py", diff_only)

    def commit(self, text: str) -> str:
        """Commit `text` as m.py on top of HEAD; returns the commit before it (the base of this change)."""
        base = git(self.repo, "rev-parse", "HEAD")
        (self.repo / "m.py").write_text(text)
        git(self.repo, "commit", "-qam", "edit")
        return base

    def test_g1_a_change_on_the_first_or_last_line_of_a_definition_packs_it(self):
        for old, new in (("def f(x):", "def f(x, y=0):"), ("    return x + a\n", "    return x + a + 1\n")):
            base = self.commit(AFTER.replace(old, new, 1))
            out = codepack.changed(self.repo, base, 100000)
            self.assertIn(f"### m.py: f\n{AFTER.replace(old, new, 1).split(chr(10) * 3)[1]}", out, old)
            self.assertNotIn("### m.py: h", out)
            self.assertNotIn("### m.py: g", out)
            self.commit(AFTER)

    def test_a_one_line_hunk_packs_only_its_definition(self):
        self.commit("def a(): return 1\ndef b(): return 2\n")
        base = self.commit("def a(): return 3\ndef b(): return 2\n")
        out = codepack.changed(self.repo, base, 100000)
        self.assertIn("### m.py: a\ndef a(): return 3", out)
        self.assertNotIn("### m.py: b", out)

    def test_the_users_diff_prefix_config_does_not_matter(self):
        cfg = self.root / "gitconfig"
        cfg.write_text("[diff]\n\tnoprefix = true\n")
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(cfg)}):
            out = codepack.changed(self.repo, self.base, 100000)
        self.assertIn("### m.py: f", out)

    def test_an_unknown_base_raises(self):
        with self.assertRaises(subprocess.CalledProcessError):
            codepack.changed(self.repo, "0" * 40, 100000)

    def test_a_diff_longer_than_limit_is_cut_at_a_line(self):
        note = "(diff truncated: run `git diff` for the rest)"
        out = codepack.changed(self.repo, self.base, 100)
        head, rest = out.split(note, 1)
        self.assertTrue(head.endswith("\n") and len(head) + len(note) + 1 <= 100)
        self.assertEqual(rest, "\n\n(truncated: 2 more definitions)")
        diff = git(self.repo, "diff", f"{self.base}...HEAD") + "\n"
        exact = codepack.changed(self.repo, self.base, len(diff))
        self.assertTrue(exact.startswith(diff.rstrip("\n") + "\n\n(truncated: 2 more definitions)"))
        self.assertNotIn(note, exact)

    def test_unparsable_file_contributes_its_diff_only(self):
        (self.repo / "m.py").write_text(AFTER + "def broken(:\n")
        git(self.repo, "commit", "-qam", "broken")
        out = codepack.changed(self.repo, self.base, 100000)
        self.assertIn("+def broken(:", out)
        self.assertNotIn("###", out)

    def test_non_python_file_contributes_its_diff_only(self):
        (self.repo / "n.txt").write_text("def f():\n    pass\n")
        git(self.repo, "add", "n.txt")
        git(self.repo, "commit", "-qm", "txt")
        out = codepack.changed(self.repo, self.base, 100000)
        self.assertIn("+def f():", out)
        self.assertNotIn("### n.txt", out)

    def test_for_reviewer_only_without_egress(self):
        local = codepack.for_reviewer(model("q", egress=False), self.repo, self.base)
        self.assertTrue(local.startswith(HEADER))
        self.assertIn("### m.py: f", local)
        self.assertEqual(codepack.for_reviewer(model("c", egress=True), self.repo, self.base), "")
        self.assertEqual(codepack.for_reviewer(model("c"), self.repo, self.base), "")
        self.assertEqual(codepack.for_reviewer(object(), self.repo, self.base), "")


class ReviewRoundTest(Repo):
    def round(self, reviewer, review_code, recast=None):
        """task._review_round with `reviewer` as the cast's reviewer, the worktree the temp repo."""
        cast = fit.Team(reviewer, reviewer, reviewer, reviewer)
        t = mock.Mock(rounds=[], context={}, dir=self.root, base_sha=self.base, id="t1")
        spec = mock.Mock(visible="spec", guarantees=("G1",), allowed_paths=("m.py",))
        with contextlib.ExitStack() as s:
            s.enter_context(mock.patch.object(reviewers, "review_when", return_value="risky"))
            s.enter_context(mock.patch.object(reviewers, "chosen", return_value=[]))
            s.enter_context(mock.patch.object(reviewers, "review_extra", return_value={}))
            s.enter_context(mock.patch.object(task, "_base_policy_text", return_value=None))
            s.enter_context(mock.patch.object(task.policy, "risk_reasons", return_value=[]))
            s.enter_context(mock.patch.object(task, "_step"))
            s.enter_context(mock.patch.object(task, "_out_of_service", return_value=set()))
            s.enter_context(mock.patch.object(agents, "code_review_prompt", return_value="PROMPT"))
            s.enter_context(mock.patch.object(agents, "review_code", side_effect=review_code))
            if recast:
                s.enter_context(mock.patch.object(task, "_recast", side_effect=recast))
            return task._review_round(t, spec, self.root, self.repo, {}, 1, mock.Mock(label="make verify"),
                                      self.root / "scratch", None, {}, cast)

    def test_g3_reviewer_with_egress_gets_todays_prompt(self):
        for m in (model("c", egress=True), model("c")):
            prompts = []
            self.round(m, lambda m_, wt, prompt, *a: prompts.append(prompt) or APPROVE)
            self.assertEqual(prompts, ["PROMPT"])

    def test_local_reviewer_gets_the_pack(self):
        prompts = []
        self.round(model("q", egress=False), lambda m_, wt, prompt, *a: prompts.append(prompt) or APPROVE)
        self.assertEqual(prompts, ["PROMPT" + codepack.for_reviewer(model("q", egress=False), self.repo,
                                                                     self.base)])
        self.assertIn("### m.py: f", prompts[0])

    def test_g1_the_review_carries_the_rounds_diff_size(self):
        review = self.round(model("c"), lambda *a: APPROVE)
        diff = task.gitutil.diff(self.repo, self.base)
        self.assertEqual(review["diff_lines"], task.policy._diff_line_count(diff))
        self.assertEqual(review["diff_lines"], 6)  # a = 1 -> a = 2, and four added lines for g

    def test_g5_recast_reviewer_with_egress_gets_todays_prompt(self):
        local, cloud = model("q", egress=False), model("c", egress=True)
        calls = []

        def review_code(m, wt, prompt, *a):
            calls.append((m.name, prompt))
            if m.egress is False:
                raise agents.AgentError("down", "unavailable")
            return APPROVE

        def recast(t, cast, role, err):
            cast.reviewer = cloud
            return True

        self.round(local, review_code, recast)
        self.assertEqual([n for n, _ in calls], ["q", "c"])
        self.assertTrue(calls[0][1].startswith("PROMPT" + HEADER))
        self.assertEqual(calls[1][1], "PROMPT")


class ReplayPackTest(Repo):
    def test_replay_packs_only_for_a_local_model(self):
        spec = "---\ntitle: T\nallowed_paths:\n  - m.py\n---\n\n## Goal\n\nChange m.py.\n\n## Guarantees\n\n- G1: x.\n"
        case = replay.Case(kind="clean", task_id="t", round_index=0, repo=str(self.repo),
                           base_sha=self.base, head=git(self.repo, "rev-parse", "HEAD"), spec_text=spec,
                           verify_label="make verify", past_blocking=[])
        for m, packed in ((model("q", egress=False), True), (model("c", egress=True), False)):
            prompts = []

            def fake(m_, wt, prompt, *a, **k):
                prompts.append(prompt)
                return APPROVE

            with mock.patch.object(agents, "review_code", side_effect=fake):
                replay.run(m, [case], self.root / "r.jsonl")
            self.assertEqual(HEADER in prompts[0], packed)
            self.assertEqual("### m.py: f" in prompts[0], packed)


if __name__ == "__main__":
    unittest.main()
