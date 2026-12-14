"""Roadmap models/S4: a Claude Code call to a model on its own endpoint compacts at the learned context window."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentkit import modelfacts, registry, runtimes  # noqa: E402

LOCAL = registry.Model(name="local", runtime="claude-code", family="f", endpoint="http://example.invalid:8080",
                       model_id="m")
HOSTED = registry.Model(name="hosted", runtime="claude-code", family="g", model_id="m")


def _obs(model, stated=None, n_ctx=None, at=1.0):
    return modelfacts.Observation(
        scope=modelfacts.scope(model), at=at, ok=n_ctx is None, input_tokens=None, output_tokens=None,
        elapsed_s=1.0, stated_context_window=stated, stated_max_output_tokens=None, overflow=n_ctx is not None,
        error_n_ctx=n_ctx, error_prompt_tokens=None, rate_limited=False)


class CompactWindowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        env = mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": str(self.base / "facts")})
        env.start()
        self.addCleanup(env.stop)

    def _settings(self, model, access, extra=None):
        req = runtimes.Request("Do it.", self.base, self.base / "x.log", access=access)
        cmd = runtimes._claude_code_args(model, req, "acceptEdits", extra)
        return json.loads(cmd[cmd.index("--settings") + 1])

    def test_a_reported_window_sets_auto_compact(self):  # G1
        modelfacts.record(_obs(LOCAL, n_ctx=52000))
        for access in ("edit", "read", "probe"):
            self.assertEqual(self._settings(LOCAL, access)["autoCompactWindow"], 52000, access)

    def test_the_reported_window_wins_over_the_stated_one(self):  # G1
        modelfacts.record(_obs(LOCAL, stated=100000, at=1.0))
        modelfacts.record(_obs(LOCAL, n_ctx=52000, at=2.0))
        self.assertEqual(self._settings(LOCAL, "edit")["autoCompactWindow"], 52000)

    def test_a_stated_window_sets_auto_compact(self):  # G2
        modelfacts.record(_obs(LOCAL, stated=100000))
        self.assertEqual(self._settings(LOCAL, "read")["autoCompactWindow"], 100000)

    def test_nothing_learned_sets_no_key(self):  # G2
        for access in ("edit", "read", "probe"):
            self.assertNotIn("autoCompactWindow", self._settings(LOCAL, access), access)

    def test_a_failure_reading_the_facts_sets_no_key(self):
        for exc in (OSError("unreadable"), ValueError("bad")):
            with mock.patch.object(modelfacts, "summary", side_effect=exc):
                self.assertNotIn("autoCompactWindow", self._settings(LOCAL, "edit"))

    def test_a_model_without_an_endpoint_gets_no_key(self):  # G3
        modelfacts.record(_obs(HOSTED, n_ctx=52000))
        for access in ("edit", "read"):
            self.assertNotIn("autoCompactWindow", self._settings(HOSTED, access), access)

    def test_a_callers_extra_settings_win(self):  # requirement 2
        modelfacts.record(_obs(LOCAL, n_ctx=52000))
        for access in ("edit", "read"):
            self.assertEqual(self._settings(LOCAL, access, {"autoCompactWindow": 9000})["autoCompactWindow"], 9000)

    def test_the_sandbox_settings_stay(self):
        modelfacts.record(_obs(LOCAL, n_ctx=52000))
        req = runtimes.Request("Do it.", self.base, self.base / "x.log", access="edit")
        expected = runtimes.sandbox_settings(req)
        got = self._settings(LOCAL, "edit")
        self.assertEqual({k: v for k, v in got.items() if k != "autoCompactWindow"}, expected)


if __name__ == "__main__":
    unittest.main()
