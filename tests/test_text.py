"""User-facing text lives in messages/<lang>.toml (agentkit/text.py), never in code.

Japanese strings were spread through the harness code (202 lines in 18 files, 2026-12-09): wording mixed with
logic, scattered, impossible to change or translate in one place. This test keeps code free of Japanese and the
catalog exact: every key the code names exists, and every key in the catalog is named by the code.
Allowed: tests, docs, and a line marked `# text-ok` (code that must contain Japanese, such as the detector in
hooks/japanese_gate.py).
"""

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentkit import text  # noqa: E402

CODE_DIRS = ("agentkit", "ageha", "agentoptimize", "agenttrace", "agenthygiene", "hooks", "adapters", "bin")
JAPANESE = re.compile(r"[぀-ヿ㐀-䶿一-鿿！-｠]")
STATIC_KEY = re.compile(r"""\bmsg\(\s*["']([a-z0-9_.]+)["']""")
DYNAMIC_KEY = re.compile(r"""\bmsg\(\s*f["']([a-z0-9_.]+)\{""")


def code_files() -> list[Path]:
    files = []
    for d in CODE_DIRS:
        for f in sorted((ROOT / d).rglob("*")):
            if f.is_file() and "__pycache__" not in f.parts and not f.name.startswith("test_") \
                    and (f.suffix == ".py" or (d == "bin" and f.read_bytes()[:2] == b"#!")):
                files.append(f)
    return files


class TextTest(unittest.TestCase):
    def test_no_japanese_in_code(self):
        hits = [f"{f.relative_to(ROOT)}:{i}: {line.strip()[:80]}"
                for f in code_files() for i, line in enumerate(f.read_text(errors="replace").splitlines(), 1)
                if JAPANESE.search(line) and "text-ok" not in line]
        self.assertEqual(hits, [], "Japanese in code (put it in messages/ja.toml and use msg()):\n" + "\n".join(hits))

    def test_catalog_and_code_agree(self):
        defined = set(text.catalog(text.DEFAULT_LANG))
        source = "\n".join(f.read_text(errors="replace") for f in code_files())
        used = set(STATIC_KEY.findall(source))
        prefixes = set(DYNAMIC_KEY.findall(source))
        self.assertEqual(sorted(used - defined), [], "keys used in code but not defined in messages/ja.toml")
        unused = sorted(k for k in defined if k not in used and not any(k.startswith(p) for p in prefixes))
        self.assertEqual(unused, [], "keys in messages/ja.toml that no code uses")

    def test_values_are_templates(self):
        for key, value in text.catalog(text.DEFAULT_LANG).items():
            with self.subTest(key):
                self.assertIsInstance(value, str)
                list(__import__("string").Formatter().parse(value))  # raises on a stray brace


if __name__ == "__main__":
    unittest.main()
