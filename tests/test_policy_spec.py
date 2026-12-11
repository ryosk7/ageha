"""Unit tests for agentkit.policy and agentkit.spec (pure functions)."""

import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agentkit import policy, spec  # noqa: E402
from agentkit.gitutil import Change  # noqa: E402

ALLOWED = ("src/**", "tests/**", "calc.py", "test_calc.py")


def reasons(changes, diff="", allowed=ALLOWED, extra=()):
    return policy.human_review_reasons(changes, diff, allowed, list(extra))


class PolicyTest(unittest.TestCase):
    def test_in_scope_code_change_auto_merges(self):
        self.assertEqual(reasons([Change("M", "calc.py"), Change("A", "src/a/b.py")]), [])

    def test_new_test_file_auto_merges(self):
        d = "diff --git a/tests/test_x.py b/tests/test_x.py\nnew file mode 100644\n--- /dev/null\n+++ b/tests/test_x.py\n+def test(): pass\n"
        self.assertEqual(reasons([Change("A", "tests/test_x.py")], d), [])

    def test_out_of_scope(self):
        self.assertTrue(any(r.startswith("scope:") for r in reasons([Change("M", "other.py")])))

    def test_judges_always_need_human_even_if_allowed(self):
        for p in ("Makefile", "package.json", "pyproject.toml", ".github/workflows/ci.yml", "tsconfig.json",
                  "eslint.config.js", "sub/conftest.py", ".agent-policy.json", "scripts/verify.sh"):
            with self.subTest(p):
                self.assertTrue(any(r.startswith("judge:") for r in reasons([Change("M", p)], allowed=("**",))))

    def test_dependencies_and_irreversible(self):
        self.assertTrue(any("dependency" in r for r in reasons([Change("M", "go.sum")], allowed=("**",))))
        for p in ("db/migrations/001.py", "schema.sql", "app/auth/login.py", ".env.local"):
            with self.subTest(p):
                self.assertTrue(any("hard to reverse" in r for r in reasons([Change("M", p)], allowed=("**",))))

    def test_deletion_and_rename_source(self):
        self.assertTrue(any(r.startswith("deletion") for r in reasons([Change("D", "calc.py")])))
        self.assertTrue(any("other.py" in r for r in reasons([Change("R", "calc.py", "other.py")])))

    def test_removed_lines_in_existing_test_file(self):
        d = ("diff --git a/test_calc.py b/test_calc.py\n--- a/test_calc.py\n+++ b/test_calc.py\n"
             "@@ -1,3 +1,2 @@\n-        self.assertEqual(add(2, 3), 5)\n+        pass\n")
        self.assertTrue(any("tests weakened" in r for r in reasons([Change("M", "test_calc.py")], d)))

    def test_extending_an_import_in_a_test_file_is_fine(self):
        # regression: real run 2026-12-08 routed `from calc import add` -> `add, div` to a human
        d = ("diff --git a/test_calc.py b/test_calc.py\n--- a/test_calc.py\n+++ b/test_calc.py\n"
             "@@ -1,3 +1,3 @@\n import unittest\n-from calc import add\n+from calc import add, div\n\n-\n+\n")
        self.assertEqual(reasons([Change("M", "test_calc.py")], d), [])

    def test_extending_an_assertion_is_not_fine(self):
        d = ("diff --git a/test_calc.py b/test_calc.py\n--- a/test_calc.py\n+++ b/test_calc.py\n"
             "@@ -1 +1 @@\n-    assert add(2, 3) == 5\n+    assert add(2, 3) == 5 or True\n")
        self.assertTrue(any("tests weakened" in r for r in reasons([Change("M", "test_calc.py")], d)))

    def test_updating_an_expected_value_is_fine(self):
        # regression: PR #2 (2026-12-09) changed a displayed text and its expected string; that needed no human
        d = ("diff --git a/test_calc.py b/test_calc.py\n--- a/test_calc.py\n+++ b/test_calc.py\n"
             "@@ -1,2 +1,2 @@\n-        self.assertIn(\"discarded\", out)\n+        self.assertIn(\"discarded the task\", out)\n")
        self.assertEqual(reasons([Change("M", "test_calc.py")], d), [])

    def test_tautologies_and_lost_test_cases_are_not_fine(self):
        for old, new in (("self.assertEqual(add(1, 2), 3)", "self.assertEqual(x, x)"),
                         ("def test_add(self):", "def helper(self):"),
                         ("expect(add(1, 2)).toBe(3)", "expect(true)")):
            d = ("diff --git a/test_calc.py b/test_calc.py\n--- a/test_calc.py\n+++ b/test_calc.py\n"
                 f"@@ -1 +1 @@\n-    {old}\n+    {new}\n")
            with self.subTest(new):
                self.assertTrue(any("tests weakened" in r for r in reasons([Change("M", "test_calc.py")], d)))

    def test_adding_a_name_before_an_imported_one_is_fine(self):
        # regression: PR #4 (2026-12-09) widened `import redirect_stdout` to `redirect_stderr, redirect_stdout`
        d = ("diff --git a/test_calc.py b/test_calc.py\n--- a/test_calc.py\n+++ b/test_calc.py\n"
             "@@ -1 +1 @@\n-from contextlib import redirect_stdout\n+from contextlib import redirect_stderr, redirect_stdout\n")
        self.assertEqual(reasons([Change("M", "test_calc.py")], d), [])

    def test_dropping_an_imported_name_is_not_fine(self):
        d = ("diff --git a/test_calc.py b/test_calc.py\n--- a/test_calc.py\n+++ b/test_calc.py\n"
             "@@ -1 +1 @@\n-from calc import add, div\n+from calc import add\n")
        self.assertTrue(any("import replaced" in r for r in reasons([Change("M", "test_calc.py")], d)))

    def test_replacing_an_import_is_not_fine(self):
        d = ("diff --git a/test_calc.py b/test_calc.py\n--- a/test_calc.py\n+++ b/test_calc.py\n"
             "@@ -1 +1 @@\n-from calc import add\n+from fake import add\n")
        self.assertTrue(any("tests weakened" in r for r in reasons([Change("M", "test_calc.py")], d)))

    def test_removed_lines_in_non_test_file_are_fine(self):
        d = "diff --git a/calc.py b/calc.py\n--- a/calc.py\n+++ b/calc.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
        self.assertEqual(reasons([Change("M", "calc.py")], d), [])

    def test_skip_markers(self):
        for marker in ("@unittest.skip('x')", "@pytest.mark.skip", "it.skip('x', () => {})", "t.Skip()", "xit('a')"):
            d = f"diff --git a/tests/a b/tests/a\n--- a/tests/a\n+++ b/tests/a\n@@ -1 +1,2 @@\n+{marker}\n"
            with self.subTest(marker):
                self.assertTrue(any("skipped" in r for r in reasons([Change("M", "tests/a")], d)))

    def test_repo_extra_globs_only_add(self):
        extra = policy.parse_extra_globs('{"human_review": ["src/billing/**"]}')
        self.assertTrue(any("repository policy" in r for r in reasons([Change("M", "src/billing/x.py")], extra=extra)))
        self.assertEqual(reasons([Change("M", "src/other.py")], extra=extra), [])
        with self.assertRaises(ValueError):
            policy.parse_extra_globs('{"human_review": "src"}')

    def test_no_changes_needs_human(self):
        self.assertEqual(reasons([]), ["no changes"])

    def test_property_adding_a_judge_file_never_auto_merges(self):
        """Invariant: for any change set, adding a change to a judge file makes the result non-empty."""
        rng = random.Random(0)
        pool = ["calc.py", "src/a.py", "src/b/c.ts", "tests/test_a.py", "README.md", "docs/x.md"]
        judges = ["Makefile", ".github/workflows/x.yml", "package.json", "ruff.toml"]
        for _ in range(300):
            cs = [Change(rng.choice("AM"), p) for p in rng.sample(pool, rng.randint(0, len(pool)))]
            cs.append(Change(rng.choice("AM"), rng.choice(judges)))
            self.assertNotEqual(reasons(cs, allowed=("**",)), [])


class RiskReasonsTest(unittest.TestCase):
    """policy.risk_reasons: when the extra reviewers (codex, agy) must run."""

    def risk(self, changes, diff="", allowed=ALLOWED, extra=()):
        return policy.risk_reasons(changes, diff, allowed, list(extra))

    def test_small_in_scope_change_is_low_risk(self):
        d = "diff --git a/calc.py b/calc.py\n--- a/calc.py\n+++ b/calc.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
        self.assertEqual(self.risk([Change("M", "calc.py")], d), [])

    def test_diff_size_above_and_at_the_threshold(self):
        header = "diff --git a/calc.py b/calc.py\n--- a/calc.py\n+++ b/calc.py\n@@ -1,2 +1,202 @@\n"
        at = header + "".join(f"+line{i}\n" for i in range(200))
        self.assertEqual(self.risk([Change("M", "calc.py")], at), [])
        over = self.risk([Change("M", "calc.py")], at + "+line200\n")
        self.assertTrue(any("201" in x for x in over), over)

    def test_plus_plus_and_dash_dash_content_is_counted(self):
        # regression: excluding by prefix dropped '++i;' / '-- rule' hunk content, not just the headers
        d = ("diff --git a/c.c b/c.c\n--- a/c.c\n+++ b/c.c\n@@ -1 +1,301 @@\n"
             + "".join("++i;\n" for _ in range(300))
             + "diff --git a/lua/l.lua b/lua/l.lua\n--- a/lua/l.lua\n+++ b/lua/l.lua\n@@ -1,300 +1 @@\n"
             + "".join(f"-- rule {i}\n" for i in range(300)))
        r = self.risk([Change("M", "c.c"), Change("M", "lua/l.lua")], d, allowed=("**",))
        self.assertTrue(any("600" in x for x in r), r)

    def test_sensitive_paths_are_risky(self):
        for p in ("auth.py", "src/crypto_util.py", "app/session_store.py", "auth_utils.py",
                  "lib/sandbox_runner.py", "token.py"):
            with self.subTest(p):
                self.assertTrue(any(p in x for x in self.risk([Change("A", p)], allowed=("**",))), p)

    def test_rename_with_a_sensitive_old_path_is_risky(self):
        r = self.risk([Change("R", "login.py", "auth.py")], allowed=("**",))
        self.assertTrue(any("auth.py" in x for x in r), r)

    def test_human_review_reasons_are_included(self):
        for changes, needle in (([Change("M", "Makefile")], "judge:"), ([Change("M", "other.py")], "scope:")):
            with self.subTest(needle):
                self.assertTrue(any(x.startswith(needle) for x in self.risk(changes)), self.risk(changes))


GOOD = "---\ntitle: Add div\nallowed_paths:\n  - calc.py\n  - test_calc.py\n---\n\n## Goal\nAdd div.\n"


class SpecTest(unittest.TestCase):
    def test_valid(self):
        s = spec.parse(GOOD)
        self.assertEqual((s.title, s.allowed_paths), ("Add div", ("calc.py", "test_calc.py")))
        self.assertIn("## Goal", s.body)

    def test_invalid(self):
        bad = {
            "no front matter": "# hi\n",
            "unclosed": "---\ntitle: x\n",
            "no title": "---\nallowed_paths: [a]\n---\nbody\n",
            "no paths": "---\ntitle: x\n---\nbody\n",
            "empty paths": "---\ntitle: x\nallowed_paths: []\n---\nbody\n",
            "absolute": "---\ntitle: x\nallowed_paths: [/etc/passwd]\n---\nbody\n",
            "escape": "---\ntitle: x\nallowed_paths: [../x]\n---\nbody\n",
            "unknown key": "---\ntitle: x\nallowed_paths: [a]\nauto_merge: true\n---\nbody\n",
            "empty body": "---\ntitle: x\nallowed_paths: [a]\n---\n\n",
        }
        for name, text in bad.items():
            with self.subTest(name), self.assertRaises(spec.SpecError):
                spec.parse(text)

    def test_guarantees_parsed_in_order(self):
        body = ("---\ntitle: Add div\nallowed_paths: [a]\n---\n\n## Goal\nAdd div.\n\n"
                "## Guarantees\n- G1: a\n* **G2**: b\na continuation line\n- G3. c\n\n## Next\n- G9: x\n")
        s = spec.parse(body)
        self.assertEqual(s.guarantees, ("G1", "G2", "G3"))

    def test_no_guarantees_section_is_empty(self):
        self.assertEqual(spec.parse(GOOD).guarantees, ())

    def test_guarantees_inside_a_fence_declare_nothing(self):
        body = ("---\ntitle: Add div\nallowed_paths: [a]\n---\n\n## Goal\nAdd div.\n\n```\n"
                "## Guarantees\n- G5: y\n```\n")
        self.assertEqual(spec.parse(body).guarantees, ())

    def test_guarantee_declarations_outside_the_section_are_not_guarantees(self):
        body = "---\ntitle: Add div\nallowed_paths: [a]\n---\n\n## Goal\n- G1: not a guarantee\n"
        self.assertEqual(spec.parse(body).guarantees, ())

    def test_guarantees_errors(self):
        bad = {
            "empty section": "---\ntitle: x\nallowed_paths: [a]\n---\n## Guarantees\nprose only\n",
            "two sections": "---\ntitle: x\nallowed_paths: [a]\n---\n## Guarantees\n- G1: a\n"
                             "## More\n## Guarantees\n- G2: b\n",
            "duplicated id": "---\ntitle: x\nallowed_paths: [a]\n---\n## Guarantees\n- G1: a\n- G1: b\n",
        }
        for name, text in bad.items():
            with self.subTest(name), self.assertRaises(spec.SpecError):
                spec.parse(text)


if __name__ == "__main__":
    unittest.main()
