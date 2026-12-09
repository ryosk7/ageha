"""Tests for agenttrace setup (settings wiring) and check."""

import json
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
CLI = HERE.parent / "bin" / "agent-trace"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
from test_task import OtlpSink  # noqa: E402


class SetupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        for d in (".claude", ".impl-config", ".codex"):
            (self.home / d).mkdir()
        (self.home / ".claude/settings.json").write_text(json.dumps({"env": {"KEEP": "1"}, "hooks": {}}))
        (self.home / ".impl-config/settings.json").write_text(json.dumps({"env": {"CLAUDE_CODE_AUTO_MODE_SERVER": "0"}}))
        (self.home / ".codex/config.toml").write_text(
            '[analytics]\nenabled = false\n\n[otel]\nmetrics_exporter = "none"\n\n[features]\nhooks = true\n')
        self.sink = OtlpSink()
        self.envfile = self.home / "langfuse.env"
        self.envfile.write_text(f"LANGFUSE_HOST={self.sink.url}\nLANGFUSE_PUBLIC_KEY=pk-lf-1\nLANGFUSE_SECRET_KEY=sk-lf-2\n")
        self.env = {**{k: v for k, v in os.environ.items() if not k.startswith("LANGFUSE_")},
                    "AGENTTRACE_HOME": str(self.home), "AGENTTRACE_ENV_FILE": str(self.envfile),
                    "AGEHA_REGISTRY": str(HERE / "models.test.json"),
                    "AGEHA_MODELS_OVERLAY": str(self.home / "models.local.json")}
        (self.home / "models.local.json").write_text(json.dumps(
            {"models": {"impl": {"config_dir": str(self.home / ".impl-config")}}}))

    def tearDown(self):
        self.sink.close()
        self.tmp.cleanup()

    def cli(self, *args):
        return subprocess.run([str(CLI), *args], capture_output=True, text=True, env=self.env)

    def settings(self, d):
        return json.loads((self.home / d / "settings.json").read_text())

    def test_setup_wires_claude_and_codex_and_is_idempotent(self):
        r = self.cli("setup")
        self.assertEqual(r.returncode, 0, r.stderr)
        for d in (".claude", ".impl-config"):
            env = self.settings(d)["env"]
            self.assertEqual(env["OTEL_TRACES_EXPORTER"], "otlp")
            self.assertEqual(env["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"], self.sink.url + "/api/public/otel/v1/traces")
            self.assertEqual(env["OTEL_METRICS_EXPORTER"], "none")
            self.assertEqual(oct((self.home / d / "settings.json").stat().st_mode & 0o777), "0o600")
        self.assertEqual(self.settings(".claude")["env"]["KEEP"], "1")
        self.assertEqual(self.settings(".impl-config")["env"]["CLAUDE_CODE_AUTO_MODE_SERVER"], "0")
        toml = tomllib.loads((self.home / ".codex/config.toml").read_text())
        self.assertEqual(toml["otel"], {"metrics_exporter": "none"})  # Codex tracing is off (noise, no usage)
        self.assertTrue(toml["features"]["hooks"])
        first = {p: p.read_text() for p in self.home.rglob("*") if p.is_file() and "bak" not in p.name}
        self.assertIn("unchanged", self.cli("setup").stdout)
        self.assertEqual(first, {p: p.read_text() for p in self.home.rglob("*") if p.is_file() and "bak" not in p.name})

    def test_off_removes_tracing_but_keeps_other_settings(self):
        self.cli("setup")
        self.assertEqual(self.cli("setup", "--off").returncode, 0)
        env = self.settings(".claude")["env"]
        self.assertEqual(env, {"KEEP": "1"})
        toml = tomllib.loads((self.home / ".codex/config.toml").read_text())
        self.assertEqual(toml["otel"], {"metrics_exporter": "none"})
        self.assertEqual(toml["analytics"], {"enabled": False})

    def test_codex_block_when_enabled_is_valid_toml(self):
        from agenttrace import otlp, setup
        block = setup.codex_block(otlp.Config("http://h", "p", "s"))
        toml = tomllib.loads(block)
        self.assertEqual(toml["otel"]["trace_exporter"]["otlp-http"]["endpoint"], "http://h/api/public/otel/v1/traces")

    def test_setup_without_keys_refuses(self):
        self.envfile.write_text("LANGFUSE_HOST=http://x\nLANGFUSE_PUBLIC_KEY=\nLANGFUSE_SECRET_KEY=\n")
        r = self.cli("setup")
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("OTEL_TRACES_EXPORTER", self.settings(".claude")["env"])

    def test_check_sends_a_span(self):
        r = self.cli("check")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len(self.sink.spans()), 1)

    def test_quoted_values_are_unquoted(self):
        self.envfile.write_text(f'LANGFUSE_SECRET_KEY="sk-lf-2"\nLANGFUSE_PUBLIC_KEY=\'pk-lf-1\'\nLANGFUSE_HOST="{self.sink.url}"\n')
        self.assertEqual(self.cli("check").returncode, 0)
        _, headers, _ = self.sink.requests[0]
        import base64
        self.assertEqual(base64.b64decode(headers["Authorization"].split()[1]).decode(), "pk-lf-1:sk-lf-2")

    def test_check_reports_rejection(self):
        self.sink.close()
        self.sink = OtlpSink(status=401)
        self.envfile.write_text(f"LANGFUSE_HOST={self.sink.url}\nLANGFUSE_PUBLIC_KEY=a\nLANGFUSE_SECRET_KEY=b\n")
        r = self.cli("check")
        self.assertEqual(r.returncode, 1)
        self.assertIn("401", r.stdout)


if __name__ == "__main__":
    unittest.main()
