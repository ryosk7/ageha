"""Harness code names roles, never models (docs/ARCHITECTURE.md, principle 10).

Models are data: their traits and connections live in models.json and the machine overlay, and agentkit/fit.py
derives every decision from traits. A model or model-family name in code ties the harness to one model and hides
that dependency. Allowed: models.json itself, tests and evals (fixtures may quote real trace data), docs
(history), and the `retired` record in hygiene.json.
"""

import json
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MODEL_NAMES = re.compile(r"qwen|llama-?[0-9]|mistral|mixtral|deepseek|gemma|phi-?[0-9]|gpt-?[0-9oa]|gemini|"
                         r"sonnet|opus|haiku|claude-[0-9]", re.I)
CODE_DIRS = ("agentkit", "ageha", "agentoptimize", "agenttrace", "agenthygiene", "adapters", "bin")


def tracked(*paths: str) -> list[Path]:
    out = subprocess.run(["git", "-C", str(ROOT), "ls-files", "--", *paths], capture_output=True, text=True).stdout
    return [ROOT / p for p in out.splitlines()]


class NoModelNamesTest(unittest.TestCase):
    def test_code_names_roles_not_models(self):
        files = tracked(*CODE_DIRS) + [f for f in tracked("hooks") if not f.name.startswith("test_")]
        files += [ROOT / "deps.json", ROOT / "Makefile"]
        hits = []
        for f in files:
            if not f.is_file():
                continue
            for n, line in enumerate(f.read_text(errors="replace").splitlines(), 1):
                if MODEL_NAMES.search(line) and "model-name-ok" not in line:
                    hits.append(f"{f.relative_to(ROOT)}:{n}: {line.strip()[:120]}")
        self.assertEqual(hits, [], "model names in harness code (describe the model in models.json instead):\n"
                         + "\n".join(hits))

    def test_hygiene_config_outside_the_retired_record(self):
        d = json.loads((ROOT / "hygiene.json").read_text())
        d.pop("retired", None)
        d.pop("_comment", None)
        self.assertIsNone(MODEL_NAMES.search(json.dumps(d)))


if __name__ == "__main__":
    unittest.main()
