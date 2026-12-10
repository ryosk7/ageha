"""Interface text is English (agentkit/text.py); the person's language is only for what agents write for them.

Japanese strings were spread through the harness code (202 lines in 18 files, 2026-12-09), and model-made
translations of the interface drifted unreviewed (2026-12-10). This keeps code free of Japanese.
"""

import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentkit import settings, text  # noqa: E402

CODE_DIRS = ("agentkit", "ageha", "agentoptimize", "agenttrace", "agenthygiene", "hooks", "adapters", "bin")
JAPANESE = re.compile("[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uff01-\uff60]")  # kana, kanji, full-width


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
                if JAPANESE.search(line)]
        self.assertEqual(hits, [], "Japanese in code (the interface is English):\n" + "\n".join(hits))


class SayTest(unittest.TestCase):
    def test_english_with_values_whatever_the_language(self):
        with mock.patch.dict(os.environ, {"AGEHA_LANG": "ja"}):
            self.assertEqual(text.say("Round {n}: {v}", n=2, v="ok"), "Round 2: ok")
            self.assertEqual(text.say("No {braces} without values"), "No {braces} without values")


class LanguageTest(unittest.TestCase):
    def test_the_environment_then_the_setting_then_english(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"AGEHA_SETTINGS_DIR": tmp, "AGEHA_LANG": "",
                                             "AGEHA_MODELS_OVERLAY": str(Path(tmp) / "none.json")}):
            self.assertEqual(text.language(), "en")
            settings.set_user({"language": "ja"})
            self.assertEqual(text.language(), "ja")
            with mock.patch.dict(os.environ, {"AGEHA_LANG": "fr"}):
                self.assertEqual(text.language(), "fr")
            settings.user_file().write_text("{broken")
            self.assertEqual(text.language(), "en")


if __name__ == "__main__":
    unittest.main()
