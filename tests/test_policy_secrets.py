"""Unit tests for the secret scan of the merge policy (agentkit.policy.added_secrets, redact).

Every synthetic key is built at run time, so no line of this file itself looks like a secret."""

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agentkit import gitutil, policy  # noqa: E402
from agentkit.gitutil import Change  # noqa: E402

AWS = "AKIA" + "Q" * 16
GITHUB = "gh" + "p_" + "a1" * 18
GITHUB_PAT = "github" + "_pat_" + "B_" * 11
API = "s" + "k-" + "ant-" + "x9" * 16
PRIVATE = "-" * 5 + "BEGIN " + "RSA PRIVATE" + " KEY" + "-" * 5
LITERAL = "Xy7" + "-q" * 10  # lower, upper, digit and symbol; no other shape
ASSIGNED = "PASSWORD" + ' = "' + LITERAL + '"'
SAMPLES = {"aws-access-key": AWS, "github-token": GITHUB, "api-key": API, "private-key": PRIVATE}


def diff(path: str, *lines: str, header: str | None = None) -> str:
    head = header if header is not None else f"+++ b/{path}"
    return (f"diff --git a/{path} b/{path}\n--- a/{path}\n{head}\n@@ -1,1 +1,{len(lines)} @@\n"
            + "".join(line + "\n" for line in lines))


class AddedSecretsTest(unittest.TestCase):
    def test_each_kind_is_detected_and_the_reason_holds_no_secret(self):  # G1
        cases = {**SAMPLES, "assigned-secret": ASSIGNED}
        cases["github-token (pat)"] = GITHUB_PAT
        for kind, text in cases.items():
            with self.subTest(kind):
                hits = policy.added_secrets(diff("calc.py", f"+x = {text!r}" if kind != "assigned-secret" else "+" + text))
                self.assertEqual(hits, [f"calc.py: {kind.split(' ')[0]}"])
                reasons = policy.human_review_reasons(
                    [Change("M", "calc.py")],
                    diff("calc.py", f"+x = {text!r}" if kind != "assigned-secret" else "+" + text), ("calc.py",))
                self.assertEqual(reasons, [f"secret?: calc.py: {kind.split(' ')[0]}"])
                secret = LITERAL if kind == "assigned-secret" else text
                self.assertFalse(any(secret in r for r in reasons))

    def test_api_key_variants(self):
        for prefix in ("s" + "k-", "s" + "k-proj-"):
            with self.subTest(prefix):
                self.assertEqual(policy.added_secrets(diff("a.py", "+k = '" + prefix + "Ab3_" * 8 + "'")),
                                 ["a.py: api-key"])

    def test_one_hit_per_line(self):
        self.assertEqual(policy.added_secrets(diff("a.py", f"+{AWS} {GITHUB} {API}")), ["a.py: aws-access-key"])

    def test_removed_and_context_lines_give_nothing(self):  # G2
        for prefix in ("-", " "):
            with self.subTest(prefix):
                d = diff("calc.py", prefix + f"x = {AWS!r}", prefix + ASSIGNED, prefix + PRIVATE)
                self.assertEqual(policy.added_secrets(d), [])
                self.assertEqual(policy.human_review_reasons([Change("M", "calc.py")], d, ("calc.py",)), [])

    def test_ordinary_code_gives_nothing(self):  # G3
        lines = ['+api_key = os.environ["API_KEY"]', "+TOKEN_RE = re.compile(r'[a-z]+')", '+password: str = ""',
                 "+head = '" + "0123456789abcdef" * 2 + "01234567'", "+# use an s" + "k-12345 style key",
                 '+API_KEY = "' + "abcdefghijklmnopqrstuvwxyz" + '"',  # one class only
                 '+SECRET = "short-Pw1"']
        self.assertEqual(policy.added_secrets(diff("calc.py", *lines)), [])

    def test_hunk_lines_starting_with_plus_are_content_and_headers_are_not(self):  # G5
        d = (diff("calc.c", f"+++i; /* {AWS} */", f"++x; /* {GITHUB} */")
             + diff(AWS + ".txt", "+plain line"))  # a header naming a key-shaped file is never content
        self.assertEqual(policy.added_secrets(d), ["calc.c: aws-access-key", "calc.c: github-token"])

    def test_dev_null_section_reports_nothing(self):
        d = diff("gone.py", f"+{AWS}", header="+++ /dev/null")
        self.assertEqual(policy.added_secrets(d), [])

    def test_unquoted_header_with_trailing_tab(self):
        d = diff("a b.py", f"+{AWS}", header="+++ b/a b.py\t")
        self.assertEqual(policy.added_secrets(d), ["a b.py: aws-access-key"])

    def test_quoted_header_is_unescaped(self):
        d = diff("x", f"+{AWS}", header='+++ "b/caf\\303\\251 \\"q\\"\\\\\\t.py"')
        self.assertEqual(policy.added_secrets(d), ['café "q"\\\t.py: aws-access-key'])

    def test_skip_marker_and_trivial_assertion_quote_no_key(self):  # G6
        old = "def test_a():\n    self.assertEqual(1, 1)\n"
        d = ("diff --git a/test_calc.py b/test_calc.py\n--- a/test_calc.py\n+++ b/test_calc.py\n@@ -1,2 +1,4 @@\n"
             + "".join(" " + x + "\n" for x in old.splitlines())
             + f'+@unittest.skip("{AWS}")\n+    self.assertTrue(True)  # {GITHUB}\n')
        changes = [Change("M", "test_calc.py")]
        for fn in (policy.human_review_reasons, policy.risk_reasons):
            with self.subTest(fn.__name__):
                out = fn(changes, d, ("test_calc.py",))
                for r in out:
                    self.assertNotIn(AWS, r)
                    self.assertNotIn(GITHUB, r)
                self.assertIn('tests skipped?: test_calc.py: @unittest.skip("<redacted:aws-access-key>")', out)
                self.assertTrue(any(r.startswith("tests weakened: test_calc.py: trivially true: ")
                                    and "<redacted:github-token>" in r for r in out), out)
                self.assertIn("secret?: test_calc.py: aws-access-key", out)
                self.assertIn("secret?: test_calc.py: github-token", out)

    def test_a_key_shaped_path_is_matched_unredacted_and_reported_redacted(self):  # G10
        path = f"cfg/{AWS}.py"
        d = diff(path, f"+k = {AWS!r}")
        changes = [Change("A", path)]
        out = policy.human_review_reasons(changes, d, ("calc.py",))
        self.assertEqual(out, ["scope: cfg/<redacted:aws-access-key>.py is outside allowed_paths",
                               "secret?: cfg/<redacted:aws-access-key>.py: aws-access-key"])
        self.assertEqual(policy.human_review_reasons(changes, d, ("cfg/**",)),
                         ["secret?: cfg/<redacted:aws-access-key>.py: aws-access-key"])  # the glob saw the real path
        risk = policy.risk_reasons(changes, d, ("calc.py",))
        self.assertTrue(risk)
        self.assertFalse(any(AWS in r for r in risk))

    def test_added_secrets_keeps_the_original_path_for_matching(self):  # G25
        path = f"cfg/{AWS}.py"
        self.assertEqual(policy.added_secrets(diff(path, f"+k = {AWS!r}")), [f"{path}: aws-access-key"])

    def test_the_kind_of_a_line_follows_the_order_of_the_shapes(self):
        self.assertEqual(policy.added_secrets(diff("a.py", f"+{PRIVATE} {AWS}")), ["a.py: aws-access-key"])
        self.assertEqual(policy.added_secrets(diff("a.py", f"+{ASSIGNED}; x = {API!r}")), ["a.py: api-key"])


class RedactTest(unittest.TestCase):
    def test_shapes_are_replaced_by_their_kind(self):
        for kind, text in SAMPLES.items():
            with self.subTest(kind):
                self.assertEqual(policy.redact(f"got {text} here"), f"got <redacted:{kind}> here")
        self.assertEqual(policy.redact(ASSIGNED), 'PASSWORD = "<redacted:assigned-secret>"')

    def test_literals_are_replaced_where_they_stand_alone(self):
        self.assertEqual(policy.redact(f"AssertionError: {LITERAL} != x", [("assigned-secret", LITERAL)]),
                         "AssertionError: <redacted:assigned-secret> != x")
        self.assertEqual(policy.redact("ab abc", [("k1", "ab"), ("k2", "abc")]), "<redacted:k1> <redacted:k2>")

    def test_a_long_run_of_word_characters_is_scanned_in_linear_time(self):
        # record.md and PR bodies are redacted whole; a quadratic pattern made a long spec or prompt hang the gate
        text = "x" * 200_000
        start = time.monotonic()
        self.assertEqual(policy.redact(text), text)
        self.assertEqual(policy.added_secrets(diff("a.py", "+" + text)), [])
        self.assertLess(time.monotonic() - start, 5)  # quadratic: minutes; linear: milliseconds

    def test_text_without_a_value_or_shape_is_unchanged(self):
        text = "make verify failed (1 test):\n  calc.py:3: assert add(1, 2) == 4\n"
        self.assertEqual(policy.redact(text), text)
        self.assertEqual(policy.redact(text, [("assigned-secret", LITERAL)]), text)


class GitDiffTest(unittest.TestCase):
    """Diffs written by Git itself, with Git's default quoting (no global config)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
        self.env.start()
        self.git("init", "-q", "-b", "main")
        self.git("commit", "-q", "--allow-empty", "-m", "base")
        self.base = gitutil.rev(self.repo, "HEAD")

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True)

    def commit_and_diff(self) -> str:
        self.git("add", "-A")
        self.git("commit", "-qm", "work")
        return gitutil.diff(self.repo, self.base)

    def test_quoted_and_spaced_names(self):  # G9
        (self.repo / "café.py").write_text(f"k = {AWS!r}\n")
        (self.repo / "a b.py").write_text(f"t = {GITHUB!r}\n")
        d = self.commit_and_diff()
        self.assertTrue(any(line.startswith('+++ "b/') and "caf" in line for line in d.splitlines()), d)
        self.assertEqual(sorted(policy.added_secrets(d)), ["a b.py: github-token", "café.py: aws-access-key"])

    def test_a_name_that_is_not_utf8_keeps_gits_escaped_form(self):  # G13
        with open(os.path.join(os.fsencode(self.repo), b"calc-\xff.py"), "w") as f:
            f.write(f"k = {AWS!r}\n")
        d = self.commit_and_diff()
        self.assertIn('+++ "b/calc-\\377.py"', d.splitlines())
        self.assertEqual(policy.added_secrets(d), ["calc-\\377.py: aws-access-key"])


if __name__ == "__main__":
    unittest.main()
