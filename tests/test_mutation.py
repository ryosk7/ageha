"""Mutation testing of the changed lines (agentkit/mutation.py; D-0064 item 2)."""

import ast
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))  # on its own, not only after another module put it there (tools/ptest.py)
sys.path.insert(0, str(HERE))  # test_task, also when run from the repository root

from agentkit import agents, events, mutation, store, tunables  # noqa: E402
from test_task import RepoFixture  # noqa: E402

GIT_ENV = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
# the test module puts the repository root on sys.path itself: the test command runs with cwd tests/
TEST_HEAD = "import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parent.parent))\n"


def _test_module(*asserts: str) -> str:
    body = "".join(f"        {a}\n" for a in asserts)
    return TEST_HEAD + f"import unittest\nimport mod\n\n\nclass T(unittest.TestCase):\n    def test_f(self):\n{body}"


def _tunables(**over):
    real = tunables.value
    return mock.patch.object(mutation.tunables, "value", side_effect=lambda n: over.get(n, real(n)))


class MutantsTest(unittest.TestCase):
    def descriptions(self, source, lines=None):
        found = mutation.mutants(source, lines or set(range(1, 100)))
        for m in found:
            ast.parse(m.source)  # every mutant is valid Python
        return [m.description for m in found]

    def test_each_operator_kind_is_swapped(self):
        cases = {"x = a < b": "`<` -> `<=`", "x = a <= b": "`<=` -> `<`", "x = a > b": "`>` -> `>=`",
                 "x = a >= b": "`>=` -> `>`", "x = a == b": "`==` -> `!=`", "x = a != b": "`!=` -> `==`",
                 "x = a and b": "`and` -> `or`", "x = a or b": "`or` -> `and`", "x = a + b": "`+` -> `-`",
                 "x = a - b": "`-` -> `+`", "x = True": "`True` -> `False`", "x = False": "`False` -> `True`",
                 "x = 7": "`7` -> `8`", "x = not a": "`not x` -> `x`"}
        for source, desc in cases.items():
            self.assertEqual(self.descriptions(source), [desc], source)

    def test_mutated_source_carries_the_mutation(self):
        [m] = mutation.mutants("def f(a):\n    return not a\n", {2})
        self.assertEqual((m.line, m.source), (2, "def f(a):\n    return a"))
        [m] = mutation.mutants("x = 3\n", {1})
        self.assertEqual(m.source, "x = 4")

    def test_one_mutant_per_comparison_operator(self):
        self.assertEqual(self.descriptions("x = a < b == c"), ["`<` -> `<=`", "`==` -> `!=`"])

    def test_only_the_given_lines_are_mutated(self):
        found = mutation.mutants("a = 1\nb = 2\nc = 3\n", {2})
        self.assertEqual([(m.line, m.description) for m in found], [(2, "`2` -> `3`")])

    def test_untouched_kinds_give_no_mutant(self):
        self.assertEqual(self.descriptions("x = a * b\ny = 'text'\nz = a is b\nw = 1.5\n"), [])

    def test_at_most_mutants_max_earliest_lines_first(self):
        source = "".join(f"v{i} = {i}\n" for i in range(1, 11))
        with _tunables(mutants_max=5):
            found = mutation.mutants(source, set(range(1, 11)))
        self.assertEqual([m.line for m in found], [1, 2, 3, 4, 5])


class GitRepo(unittest.TestCase):
    """A git repo with `mod.py` and `tests/` committed as the base."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name) / "repo"
        (self.repo / "tests").mkdir(parents=True)
        env = mock.patch.dict(os.environ, {**GIT_ENV, "AGEHA_FACTS_DIR": str(Path(self.tmp.name) / "facts")})
        env.start()
        self.addCleanup(env.stop)
        self.git("init", "-q", "-b", "main")
        (self.repo / "mod.py").write_text("def f(a, b):\n    return False\n")
        (self.repo / "README.md").write_text("base\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True,
                              text=True).stdout.strip()

    def change(self, files: dict[str, str]) -> None:
        for path, text in files.items():
            (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / path).write_text(text)
        self.git("add", "-A")
        self.git("commit", "-qm", "change")

    def worktrees(self) -> int:
        return self.git("worktree", "list").count("\n") + 1


class RunTest(GitRepo):
    def test_a_survivor_is_reported_and_a_stronger_test_kills_it(self):  # G1
        self.change({"mod.py": "def f(a, b):\n    return a < b\n",
                     "tests/test_mod.py": _test_module("self.assertTrue(mod.f(1, 2))")})
        r = mutation.run(self.repo, self.base, ("tests/test_mod.py",))
        self.assertIn(mutation.Survivor("`<` -> `<=`", "mod.py", 2), r.survivors)
        self.assertEqual((r.run, r.killed + len(r.survivors)), (1, 1))
        self.change({"tests/test_mod.py": _test_module("self.assertTrue(mod.f(1, 2))", "self.assertFalse(mod.f(2, 2))")})
        r = mutation.run(self.repo, self.base, ("tests/test_mod.py",))
        self.assertEqual((r.run, r.killed, r.survivors, r.timed_out), (1, 1, (), 0))

    def test_no_python_code_gives_none(self):  # G2
        self.change({"README.md": "changed\n", "tests/test_mod.py": _test_module("self.assertTrue(True)")})
        self.assertIsNone(mutation.run(self.repo, self.base, ("tests/test_mod.py",)))

    def test_no_test_module_gives_none(self):  # G2
        self.change({"mod.py": "def f(a, b):\n    return a < b\n", "tests/fake_gh.sh": "exit 0\n",
                     "tests/models.test.json": "{}\n"})
        self.assertIsNone(mutation.run(self.repo, self.base, ()))
        self.assertIsNone(mutation.run(self.repo, self.base, ("tests/fake_gh.sh", "tests/models.test.json")))

    def test_a_timed_out_mutant_counts_as_killed(self):
        self.change({"mod.py": "def f(n):\n    i = 0\n    while i < n:\n        i = i + 1\n    return i\n",
                     "tests/test_mod.py": _test_module("self.assertEqual(mod.f(3), 3)")})
        with _tunables(mutant_timeout_s=2):
            r = mutation.run(self.repo, self.base, ("tests/test_mod.py",))
        # 0->1 survives; `<`->`<=`, 1->2 fail; `+`->`-` loops until the timeout
        self.assertEqual((r.run, r.killed, r.timed_out), (4, 3, 1))
        self.assertEqual([s.description for s in r.survivors], ["`0` -> `1`"])
        self.assertEqual(self.worktrees(), 1)  # G3

    def test_temp_worktree_is_removed_and_task_worktree_untouched_when_a_run_raises(self):  # G3
        source = "def f(a, b):\n    return a < b\n"
        self.change({"mod.py": source, "tests/test_mod.py": _test_module("self.assertTrue(mod.f(1, 2))")})
        real, calls = mutation._run_tests, []

        def boom(*a):
            calls.append(a)
            if len(calls) == 2:  # the first mutant
                raise RuntimeError("boom")
            return real(*a)

        with mock.patch.object(mutation, "_run_tests", side_effect=boom), self.assertRaises(RuntimeError):
            mutation.run(self.repo, self.base, ("tests/test_mod.py",))
        self.assertEqual(self.worktrees(), 1)
        self.assertEqual((self.repo / "mod.py").read_text(), source)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_a_failing_unmutated_run_gives_none_and_runs_no_mutant(self):  # G5
        self.change({"mod.py": "def f(a, b):\n    return a < b\n",
                     "tests/test_mod.py": TEST_HEAD + "import missing_module\n"})
        with mock.patch.object(mutation, "mutants", wraps=mutation.mutants) as made:
            self.assertIsNone(mutation.run(self.repo, self.base, ("tests/test_mod.py",)))
        made.assert_not_called()
        self.assertEqual(self.worktrees(), 1)

    def test_a_test_path_head_does_not_have_gives_none(self):  # G5
        self.change({"mod.py": "def f(a, b):\n    return a < b\n"})
        self.assertIsNone(mutation.run(self.repo, self.base, ("gone/test_x.py",)))
        self.assertEqual(self.worktrees(), 1)

    def test_a_slow_unmutated_run_gives_none_and_runs_no_mutant(self):  # G5
        self.change({"mod.py": "def f(a, b):\n    return a < b\n",
                     "tests/test_mod.py": _test_module("self.assertTrue(mod.f(1, 2))")})
        with mock.patch.object(mutation, "_run_tests", return_value=(True, False, 31.0)) as runs, \
                _tunables(mutant_timeout_s=60):
            self.assertIsNone(mutation.run(self.repo, self.base, ("tests/test_mod.py",)))
        self.assertEqual(runs.call_count, 1)
        self.assertEqual(self.worktrees(), 1)

    def test_the_test_command_gets_the_verify_environment(self):
        self.change({"mod.py": "def f(a, b):\n    return a < b\n",
                     "Makefile": "export AGEHA_LANG = en\nexport OTHER_NAME = some value\n\nverify:\n\ttrue\n",
                     "tests/test_mod.py": _test_module(
                         "self.assertTrue(mod.f(1, 2))",
                         "import os; self.assertEqual(os.environ['OTHER_NAME'], 'some value')",
                         "self.assertNotIn('AGEHA_REPORT', os.environ)",
                         "self.assertNotEqual(os.environ['AGEHA_FACTS_DIR'], 'outer')")})
        with mock.patch.dict(os.environ, {"AGEHA_REPORT": "/x", "AGEHA_FACTS_DIR": "outer"}):
            r = mutation.run(self.repo, self.base, ("tests/test_mod.py",))
        self.assertIsNotNone(r)  # the unmutated run passed only in that environment
        self.assertEqual(len(r.survivors), 1)


class SectionTest(unittest.TestCase):
    def test_section_lists_the_survivors_as_measured_evidence(self):
        s = agents.surviving_mutants_section([{"description": "`<` -> `<=`", "file": "mod.py", "line": 2}])
        self.assertIn("Measured, not opinion: these mutants of the changed lines pass the change's tests: "
                      "mod.py:2 `<` -> `<=`.", s)
        self.assertIn("blocking finding (basis acceptance-criterion, the guarantee's id", s)
        self.assertIn("no guarantee covers is minor", s)


class PipelineTest(RepoFixture):
    def test_survivors_reach_the_round_the_events_and_the_review_prompt(self):
        (self.repo / "Makefile").write_text("verify:\n\t@[ ! -e test_calc.py ] || python3 -m unittest -q test_calc\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "test runner")
        self.script("implement-1.sh",
                    "printf 'def lt(a, b):\\n    return a < b\\n' >> calc.py\n"
                    "printf 'import unittest\\nimport calc\\n\\n\\nclass T(unittest.TestCase):\\n"
                    "    def test_lt(self):\\n        self.assertTrue(calc.lt(1, 2))\\n' > test_calc.py\n")
        rc, r = self.run_task()
        rnd = self.task_state(r)["rounds"][0]
        self.assertIs(rnd["tests_catch_change"], True, r)
        self.assertEqual(rnd["mutant_survivors"], [{"description": "`<` -> `<=`", "file": "calc.py", "line": 4}])
        prompt = (self.fake / "prompt-review-1.txt").read_text()
        self.assertIn("calc.py:4 `<` -> `<=`", prompt)
        old_root, store.ROOT = store.ROOT, self.state
        try:
            measured = [e.payload for e in events.for_task(r["task"])
                        if e.type == "verified" and e.payload.get("label") == "mutation testing"]
        finally:
            store.ROOT = old_root
        self.assertEqual([(p["ok"], p["summary"], p["mutants"]) for p in measured],
                         [(False, "1 of 1 mutants survived", 1)])
        self.assertIn("baseline_s", measured[0])
        self.assertEqual(self.git("worktree", "list").count("ageha-mutation"), 0)


if __name__ == "__main__":
    unittest.main()
