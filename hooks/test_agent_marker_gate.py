import unittest
from pathlib import Path

from agent_marker_gate import decide


def denied(cmd: str) -> bool:
    out = decide({"tool_name": "Bash", "tool_input": {"command": cmd}})
    return bool(out) and out["hookSpecificOutput"]["permissionDecision"] == "deny"


class AgentMarkerGateTest(unittest.TestCase):
    def test_unmarked_agent_calls_are_denied(self):
        for cmd in ["claude -p 'hi'", "ageha-agent m1 -p --output-format json < spec.md",
                    "cd /tmp && codex exec --ephemeral -o out.txt -", "timeout 300 agy -p 'x' --output-format json",
                    "~/.local/bin/ageha-agent m1 --print hi", "echo x | claude --model sonnet -p",
                    "cd /tmp\nagy --output-format json -p=hi", "out=$(codex exec -)", "FOO=1 claude -p x",
                    "cat > f <<'EOF'\nx\nEOF\nclaude -p after-heredoc", "claude -p - <<EOF\nprompt\nEOF"]:
            self.assertTrue(denied(cmd), cmd)

    def test_marked_calls_pass(self):
        for cmd in ["AGENT_TO_AGENT=1 claude -p hi", "export AGENT_TO_AGENT=1; codex exec -",
                    "AGENT_TO_AGENT=0 agy -p 'test the gate'"]:
            self.assertFalse(denied(cmd), cmd)

    def test_non_agent_or_interactive_commands_pass(self):
        for cmd in ["codex login --device-auth", "claude --version", "agy help", "rex run -- codex",
                    "grep -n 'claude -p' notes.md", "agent-task run -C repo spec.md", "ls ~/.claude", "git log -p",
                    "python3 -m pytest -p no:cacheprovider",
                    "python3 - <<'EOF'\n    # agy -p takes the prompt as its value\n    cmd = [AGY, \"-p\"]\nEOF",
                    "echo 'run claude -p later'",
                    "cat > f.py <<'EOF'\n\"\"\"Pass it to child CLIs; claude -p nests its spans.\"\"\"\nEOF\necho done"]:
            self.assertFalse(denied(cmd), cmd)

    def test_agent_commands_come_from_the_profiles_and_their_aliases(self):
        import json
        import os
        import tempfile
        from unittest import mock
        import agent_marker_gate
        with tempfile.TemporaryDirectory() as tmp:
            overlay = Path(tmp) / "models.local.json"
            overlay.write_text(json.dumps({"models": {"m1": {"runtime": "claude-code", "aliases": ["my-local"]}}}))
            with mock.patch.dict(os.environ, {"AGEHA_MODELS_OVERLAY": str(overlay)}):
                names = agent_marker_gate.agent_commands()
        self.assertTrue({"claude", "codex", "agy", "ageha-agent", "my-local"} <= set(names))

    def test_other_tools_ignored(self):
        self.assertIsNone(decide({"tool_name": "Read", "tool_input": {"file_path": "claude -p"}}))


if __name__ == "__main__":
    unittest.main()
