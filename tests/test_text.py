"""Interface text is English in the code and translated for the user (agentkit/text.py).

Japanese strings were spread through the harness code (202 lines in 18 files, 2026-12-09). This keeps code free of
Japanese, keeps say()'s first argument a literal (so `ageha translate` finds every template), and pins the rules
that make translation safe: a translation is used only with the template's exact placeholders, a missing one
shows English, and a failed model call loses nothing.
"""

import ast
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentkit import text  # noqa: E402

CODE_DIRS = ("agentkit", "ageha", "agentoptimize", "agenttrace", "agenthygiene", "hooks", "adapters", "bin")
JAPANESE = re.compile(r"[぀-ヿ㐀-䶿一-鿿！-｠]")


def code_files() -> list[Path]:
    files = []
    for d in CODE_DIRS:
        for f in sorted((ROOT / d).rglob("*")):
            if f.is_file() and "__pycache__" not in f.parts and not f.name.startswith("test_") \
                    and (f.suffix == ".py" or (d == "bin" and f.read_bytes()[:2] == b"#!")):
                files.append(f)
    return files


class CodeTest(unittest.TestCase):
    def test_no_japanese_in_code(self):
        hits = [f"{f.relative_to(ROOT)}:{i}: {line.strip()[:80]}"
                for f in code_files() for i, line in enumerate(f.read_text(errors="replace").splitlines(), 1)
                if JAPANESE.search(line) and "text-ok" not in line]
        self.assertEqual(hits, [], "Japanese in code (write English and pass it through say()):\n" + "\n".join(hits))

    def test_say_takes_a_literal_template(self):
        bad = []
        for f in code_files():
            if f.suffix != ".py":
                continue
            for node in ast.walk(ast.parse(f.read_text())):
                if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == "say":
                    first = node.args[0] if node.args else None
                    if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
                        bad.append(f"{f.relative_to(ROOT)}:{node.lineno}")
                    else:
                        text.fields(first.value)  # a valid template
        self.assertEqual(bad, [], "say() needs a literal English template (values go in keywords)")

    def test_the_templates_are_found(self):
        self.assertGreater(len(text.templates_in_code()), 50)


class SayTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {"AGEHA_TEXT_DIR": self.tmp.name, "AGEHA_LANG": "ja", "AGEHA_TRANSLATE": "0"})
        env.start()
        self.addCleanup(env.stop)
        text._table.cache_clear()
        self.addCleanup(text._table.cache_clear)

    def table(self, d):
        Path(self.tmp.name, "ja.json").write_text(json.dumps(d, ensure_ascii=False))
        text._table.cache_clear()

    def test_english_until_translated_then_the_translation_with_values(self):
        self.assertEqual(text.say("Round {n}", n=2), "Round 2")
        self.table({"Round {n}": "ラウンド {n}"})  # text-ok
        self.assertEqual(text.say("Round {n}", n=2), "ラウンド 2")  # text-ok

    def test_a_translation_that_changes_the_placeholders_is_not_used(self):
        self.table({"Round {n}": "ラウンド {m}", "Done": "完了 {x}", "Bad {n}": "壊れた {n"})  # text-ok
        self.assertEqual(text.say("Round {n}", n=2), "Round 2")
        self.assertEqual(text.say("Done"), "Done")
        self.assertEqual(text.say("Bad {n}", n=1), "Bad 1")

    def test_english_needs_no_table(self):
        with mock.patch.dict(os.environ, {"AGEHA_LANG": "en"}):
            self.assertEqual(text.say("Literal {{braces}} and {n}", n=1), "Literal {braces} and 1")

    def test_fill_keeps_only_valid_answers_and_survives_a_failed_batch(self):
        def ask(lang, batch):
            if "Boom" in batch:
                raise RuntimeError("model down")
            return {"A {x}": "あ {x}", "B {y}": "い"}  # text-ok
        self.assertEqual(text.fill("ja", ["A {x}", "B {y}"], ask=ask), 1)
        self.assertEqual(text.say("A {x}", x=1), "あ 1")  # text-ok
        self.assertEqual(text.say("B {y}", y=1), "B 1")
        with mock.patch.object(text, "BATCH", 1):
            self.assertEqual(text.fill("ja", ["Boom", "A {x}", "B {y}"], ask=ask), 0)  # A already there
        self.assertEqual(text.say("A {x}", x=2), "あ 2")  # text-ok

    def test_a_missing_template_is_queued_for_the_background_translator(self):
        with mock.patch.dict(os.environ, {"AGEHA_TRANSLATE": "1"}), \
                mock.patch.object(text.subprocess, "Popen") as popen, mock.patch.object(text, "_requested", set()):
            popen.return_value.pid = 999999999
            text.say("Hello {who}", who="x")
            text.say("Hello {who}", who="y")
        queued = Path(self.tmp.name, "ja.pending").read_text().splitlines()
        self.assertEqual(queued, ['"Hello {who}"'])
        self.assertEqual(popen.call_count, 1)


if __name__ == "__main__":
    unittest.main()
