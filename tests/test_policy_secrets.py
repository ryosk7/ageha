"""Secrets in added diff lines hold a change for the person (team/S11, D-0066).

Every secret-shaped value is built from pieces so this file holds no literal secret."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agentkit import policy  # noqa: E402
from agentkit.gitutil import Change  # noqa: E402

ALLOWED = ("src/**", "tests/**")
ALNUM20 = "Ab3" * 6 + "Zz"  # 20 characters, letters and digits

EXAMPLES = {
    "private key": "-----BEGIN RSA " + "PRIVATE KEY-----",
    "AWS access key": 'v = "' + "AK" + "IA" + "ABCDEFGH23456789" + '"',
    "GitHub token": 'v = "' + "gh" + "p_" + "a1B2" * 9 + '"',
    "Anthropic/OpenAI key": 'v = "' + "sk" + "-ant-" + "Q7x" * 12 + '"',
    "Google API key": 'v = "' + "AI" + "za" + "Sy" + "k" * 33 + '"',
    "Slack token": 'v = "' + "xo" + "xb-" + "1234567890-abcdef" + '"',
    "assigned secret": "pass" + 'word = "' + ALNUM20 + '"',
}


def diff(added, path="src/app.py", removed=(), context=()):
    """A one-hunk diff: context lines first, then removed, then added. New-file lines start at 10."""
    body = [" " + c for c in context] + ["-" + r for r in removed] + ["+" + a for a in added]
    old_n, new_n = len(context) + len(removed), len(context) + len(added)
    return (f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
            f"@@ -10,{old_n} +10,{new_n} @@\n" + "\n".join(body) + "\n")


def reasons(d, path="src/app.py"):
    return policy.human_review_reasons([Change("M", path)], d, ALLOWED, [])


def secret_reasons(d, path="src/app.py"):
    return [r for r in reasons(d, path) if r.startswith("secret:")]


class SecretPatternTest(unittest.TestCase):
    def test_each_pattern_gives_one_reason_with_file_line_and_kind(self):  # G1
        for kind, line in EXAMPLES.items():
            with self.subTest(kind):
                got = secret_reasons(diff(["x = 1", line], context=["ctx"]))
                self.assertEqual(got, [f"secret: src/app.py:12: {kind}"])
                secret_part = line.split('"')[1] if '"' in line else line
                self.assertNotIn(secret_part, got[0])

    def test_github_fine_grained_pat(self):
        line = 'v = "' + "github" + "_pat_" + "A1b_" * 16 + '"'
        self.assertEqual(secret_reasons(diff([line])), ["secret: src/app.py:10: GitHub token"])

    def test_assigned_secret_inside_longer_identifiers(self):
        for line in ("DB_PASS" + 'WORD = "' + ALNUM20 + '"',
                     "client_sec" + 'ret = "' + ALNUM20 + '"',
                     "GITHUB_TO" + 'KEN: "' + ALNUM20 + '"',
                     '"api' + '_key": "' + ALNUM20 + '"'):
            with self.subTest(line[:8]):
                self.assertEqual(secret_reasons(diff([line])), ["secret: src/app.py:10: assigned secret"])

    def test_placeholders_and_lookups_give_none(self):  # G2, G5
        for line in ('secret_key = os.environ["X"]',
                     'token = os.environ["X"]',
                     'password = "changeme"',
                     'password = "' + "Ab3" * 5 + 'Zz"',  # 17 characters: below the 20 minimum
                     'password = "' + "a" * 25 + '"',  # no digit
                     'APPROVAL_TOKEN = "approval.token"',
                     '{"approved_via": "chat", "token": "a-wrong-token"}',
                     'secret = "dummy-key-1234"'):
            with self.subTest(line):
                self.assertEqual(secret_reasons(diff([line])), [])

    def test_removed_and_context_lines_give_none(self):  # G2
        d = diff(["x = 1"], removed=[EXAMPLES["AWS access key"]], context=[EXAMPLES["private key"]])
        self.assertEqual(secret_reasons(d), [])

    def test_line_numbers_follow_hunks_and_files(self):
        key = EXAMPLES["Google API key"]
        d = ("diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n"
             "@@ -1,3 +1,3 @@\n ctx\n-old\n+new\n\\ No newline at end of file\n ctx\n"
             "@@ -40,2 +40,3 @@\n ctx\n+" + key + "\n ctx\n"
             "diff --git a/src/b.py b/src/b.py\nnew file mode 100644\n--- /dev/null\n+++ b/src/b.py\n"
             "@@ -0,0 +1,2 @@\n+++ not a header\n+" + key + "\n")
        self.assertEqual(policy.added_secrets(d), ["src/a.py:41: Google API key", "src/b.py:2: Google API key"])

    def test_line_separators_inside_a_line_do_not_end_the_hunk_early(self):
        key = EXAMPLES["Google API key"]
        for sep in ("\f", "\v", "\x1c", "\x85", " ", " "):
            with self.subTest(repr(sep)):
                d = ("diff --git a/src/a.py b/src/a.py\nnew file mode 100644\n--- /dev/null\n+++ b/src/a.py\n"
                     f"@@ -0,0 +1,3 @@\n+x = 1{sep}\n+y = 2\n+{key}\n")
                self.assertEqual(policy.added_secrets(d), ["src/a.py:3: Google API key"])

    def test_quoted_or_unknown_file_header_still_reports_the_hit(self):
        key = EXAMPLES["Google API key"]
        quoted = ('diff --git "a/\\343\\201\\202.py" "b/\\343\\201\\202.py"\nnew file mode 100644\n'
                  '--- /dev/null\n+++ "b/\\343\\201\\202.py"\n@@ -0,0 +1 @@\n+' + key + "\n")
        self.assertEqual(policy.added_secrets(quoted), ['"b/\\343\\201\\202.py":1: Google API key'])
        bare = "@@ -0,0 +1 @@\n+" + key + "\n"
        self.assertEqual(policy.added_secrets(bare), ["?:1: Google API key"])

    def test_no_secret_gives_same_reasons_as_before(self):  # G3
        d = diff(["import unittest", "@unittest.skip('x')", "def f(): pass"], path="tests/test_x.py")
        got = reasons(d, "tests/test_x.py")
        self.assertEqual([r for r in got if not r.startswith("secret:")], got)
        self.assertTrue(any(r.startswith("tests skipped?:") for r in got))
        self.assertEqual(reasons(diff(["x = 1"])), [])


if __name__ == "__main__":
    unittest.main()
