"""The ageha subcommands hygiene accepts in docs and memory are exactly those the CLI documents.

hygiene.json was kept by hand and missed `recheck` and `models`; a memory note naming `ageha recheck` then
failed the hygiene check (2026-12-09).
"""

import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


class CliSurfaceTest(unittest.TestCase):
    def test_hygiene_knows_every_documented_ageha_subcommand(self):
        from ageha import cli
        documented = {c for m in re.finditer(r"^  ageha ([a-z|]+)", cli.__doc__, re.M) for c in m.group(1).split("|")}
        listed = set(json.loads((ROOT / "hygiene.json").read_text())["subcommands"]["ageha"])
        self.assertEqual(listed, documented)


if __name__ == "__main__":
    unittest.main()
