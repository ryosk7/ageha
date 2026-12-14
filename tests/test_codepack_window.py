"""Roadmap models/S4: the context pack's size follows the implementer's learned context window."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentkit import codepack, modelfacts, registry, task, tunables  # noqa: E402
from agentkit.spec import Spec  # noqa: E402

MODEL = registry.Model(name="impl", runtime="fake", family="f", egress=False)


def _obs(stated=None, n_ctx=None, at=1.0):
    return modelfacts.Observation(
        scope=modelfacts.scope(MODEL), at=at, ok=n_ctx is None, input_tokens=None, output_tokens=None,
        elapsed_s=1.0, stated_context_window=stated, stated_max_output_tokens=None, overflow=n_ctx is not None,
        error_n_ctx=n_ctx, error_prompt_tokens=None, rate_limited=False)


class PackLimitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.facts = Path(self.tmp.name) / "facts"
        env = mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": str(self.facts)})
        env.start()
        self.addCleanup(env.stop)

    def test_the_new_tunables_start_where_the_spec_says(self):
        self.assertEqual(tunables.value("codepack_window_share"), 0.08)
        self.assertEqual(tunables.value("codepack_min_chars"), 4000)

    def test_no_facts_keeps_codepack_chars(self):  # G1
        self.assertEqual(task._pack_limit(MODEL), tunables.value("codepack_chars"))
        self.assertEqual(task._pack_limit(MODEL), 24000)

    def test_a_reported_window_bounds_the_pack(self):  # G2
        modelfacts.record(_obs(n_ctx=50000))
        self.assertEqual(task._pack_limit(MODEL), 16000)

    def test_a_large_stated_window_is_capped_by_codepack_chars(self):  # G2
        modelfacts.record(_obs(stated=1_000_000))
        self.assertEqual(task._pack_limit(MODEL), 24000)

    def test_the_reported_window_wins_over_the_stated_one(self):  # G3
        modelfacts.record(_obs(stated=1_000_000, at=1.0))
        modelfacts.record(_obs(n_ctx=50000, at=2.0))
        modelfacts.record(_obs(stated=1_000_000, at=3.0))
        self.assertEqual(task._pack_limit(MODEL), 16000)

    def test_a_small_window_gets_the_floor(self):  # G3
        modelfacts.record(_obs(n_ctx=4096))
        self.assertEqual(task._pack_limit(MODEL), 4000)

    def test_a_failure_reading_the_facts_keeps_codepack_chars(self):
        for exc in (OSError("unreadable"), ValueError("bad")):
            with mock.patch.object(modelfacts, "summary", side_effect=exc):
                self.assertEqual(task._pack_limit(MODEL), 24000)

    def test_learned_tunables_are_read(self):
        modelfacts.record(_obs(n_ctx=50000))
        tunables.learn("codepack_window_share", 0.05, "test", samples=10)
        self.assertEqual(task._pack_limit(MODEL), 10000)
        tunables.learn("codepack_min_chars", 12000, "test", samples=10)
        self.assertEqual(task._pack_limit(MODEL), 12000)

    def test_facts_are_not_written(self):
        modelfacts.record(_obs(n_ctx=50000))
        before = {p.name: p.read_bytes() for p in self.facts.iterdir()}
        task._pack_limit(MODEL)
        self.assertEqual({p.name: p.read_bytes() for p in self.facts.iterdir()}, before)

    def test_the_round_start_passes_the_learned_limit_to_the_packer(self):
        modelfacts.record(_obs(n_ctx=50000))
        wt = Path(self.tmp.name) / "wt"
        (wt / "pkg").mkdir(parents=True)
        (wt / "pkg" / "mod.py").write_text("def first(a):\n    return a + 1\n")
        body = "\n## What to change\n\npkg/mod.py `first`\n"
        spec = Spec(title="t", allowed_paths=("pkg/mod.py",), body=body,
                    raw="---\ntitle: t\nallowed_paths:\n- pkg/mod.py\n---\n" + body)
        t = SimpleNamespace(worktree=str(wt), context={"decisions": []}, contract={"advice": []},
                            implementer_session=None)
        with mock.patch.object(codepack, "pack", return_value="") as pack:
            task._round_start(t, spec, wt, wt, {}, SimpleNamespace(implementer=MODEL), None, None, None,
                              "CONTEXT\n", [])
        self.assertEqual(pack.call_args.args[2], 16000)


if __name__ == "__main__":
    unittest.main()
