import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HOOK = Path(__file__).resolve().parent / "edit_check.py"


def run(payload: dict) -> dict:
    p = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout) if p.stdout.strip() else {}


class EditCheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def edit(self, name: str, text: str, tool="Edit", relative=False) -> dict:
        (self.dir / name).write_text(text)
        path = name if relative else str(self.dir / name)
        return run({"tool_name": tool, "tool_input": {"file_path": path}, "cwd": str(self.dir)})

    def test_python_syntax_error_blocks_with_location(self):
        out = self.edit("a.py", "def f(:\n    pass\n")
        self.assertEqual(out["decision"], "block")
        self.assertIn("a.py", out["reason"])
        self.assertIn("line 1", out["reason"])

    def test_valid_files_pass(self):
        for name, text in (("a.py", "x = 1\n"), ("a.json", "{}"), ("a.sh", "echo hi\n"), ("a.txt", "{{{")):
            self.assertEqual(self.edit(name, text, tool="Write"), {}, name)

    def test_json_and_shell_errors(self):
        self.assertIn("invalid JSON", self.edit("a.json", "{,}")["reason"])
        self.assertIn("shell syntax", self.edit("a.sh", "if then fi (\n")["reason"])

    def test_relative_path_resolves_against_cwd(self):
        self.assertEqual(self.edit("b.py", "def (\n", relative=True)["decision"], "block")

    def test_other_tools_and_bad_input_pass(self):
        self.assertEqual(run({"tool_name": "Read", "tool_input": {"file_path": "/nonexistent.py"}}), {})
        p = subprocess.run([sys.executable, str(HOOK)], input="not json", capture_output=True, text=True)
        self.assertEqual((p.returncode, p.stdout), (0, ""))


if __name__ == "__main__":
    unittest.main()
