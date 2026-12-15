"""Roadmap team/S9: the implementer's first prompt carries the source of the code the spec names."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentkit import agents, codepack, registry, task  # noqa: E402
from agentkit.spec import Spec  # noqa: E402

MOD = '''"""A module."""

import os


def first(a):
    return a + 1


@decorated
class Second:
    x = 1

    def method(self):
        return 2


def third():
    pass
'''

HEADER = "\n\nCODE THE SPEC NAMES (as in your worktree when this task started; read more only if you need it):\n"


class PackTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.wt = Path(self.tmp.name)
        (self.wt / "pkg").mkdir()
        (self.wt / "pkg" / "mod.py").write_text(MOD)
        (self.wt / "pkg" / "broken.py").write_text("def broken(:\n")

    def test_named_definitions_in_order_of_first_mention_once_each(self):
        spec = ("## Goal\n\nSee pkg/mod.py `first` (not packed: outside the sections).\n\n"
                "## What to change\n\n1. `pkg/mod.py` `Second`: add a field.\n"
                "2. pkg/mod.py `first` (line 6) and again `Second`.\n\n"
                "## Tests to change\n\npkg/mod.py\n   `third`\n")
        out = codepack.pack(spec, self.wt, 10_000)
        second = "@decorated\nclass Second:\n    x = 1\n\n    def method(self):\n        return 2"
        self.assertEqual(out, "# pkg/mod.py:10\n" + second + "\n\n"
                              "# pkg/mod.py:6\ndef first(a):\n    return a + 1\n\n"
                              "# pkg/mod.py:18\ndef third():\n    pass")

    def test_a_bare_pair_counts_anywhere_and_a_name_two_lines_down_does_not(self):
        spec = ("## Goal\n\nThe `pkg/mod.py` `third` function.\n\n"
                "## What to change\n\npkg/mod.py is the file.\n\nLater: `first`.\n")
        self.assertEqual(codepack.pack(spec, self.wt, 10_000), "# pkg/mod.py:18\ndef third():\n    pass")

    def test_what_to_build_only_when_the_others_are_absent(self):
        build = "## What to build\n\npkg/mod.py `third`\n"
        self.assertIn("def third", codepack.pack(build, self.wt, 10_000))
        both = "## What to change\n\nnothing here\n\n" + build
        self.assertEqual(codepack.pack(both, self.wt, 10_000), "")

    def test_missing_names_files_and_unparsable_files_are_skipped(self):
        spec = ("## What to change\n\npkg/mod.py `nope` and `method`\npkg/gone.py `first`\n"
                "pkg/broken.py `broken`\n../outside.py `x`\npkg/mod.py `first`\n")
        self.assertEqual(codepack.pack(spec, self.wt, 10_000), "# pkg/mod.py:6\ndef first(a):\n    return a + 1")

    def test_no_references_give_nothing(self):
        self.assertEqual(codepack.pack("## What to change\n\nMake it faster.\n", self.wt, 10_000), "")

    def test_the_limit_stops_adding_and_lists_the_rest(self):
        spec = "## What to change\n\npkg/mod.py `first` `third` `Second`\n"
        one = "# pkg/mod.py:6\ndef first(a):\n    return a + 1"
        out = codepack.pack(spec, self.wt, len(one) + 5)
        self.assertEqual(out, one + "\n\npkg/mod.py:third\npkg/mod.py:Second")
        # the code stays within the limit; only the list of left-out names comes on top
        self.assertLessEqual(len(out) - len("\n\npkg/mod.py:third\npkg/mod.py:Second"), len(one) + 5)
        self.assertEqual(codepack.pack(spec, self.wt, 5), "pkg/mod.py:first\npkg/mod.py:third\npkg/mod.py:Second")

    def test_code_that_fits_the_limit_exactly_is_kept(self):
        one = "# pkg/mod.py:6\ndef first(a):\n    return a + 1"
        self.assertEqual(codepack.pack("## What to change\n\npkg/mod.py `first`\n", self.wt, len(one)), one)
        # a later name left out does not take an earlier block that fits; only its list comes on top of the limit
        spec = "## What to change\n\npkg/mod.py `first` `third`\n"
        self.assertEqual(codepack.pack(spec, self.wt, len(one)), one + "\n\npkg/mod.py:third")

    def test_two_spellings_of_one_file_pack_once(self):
        spec = "## What to change\n\npkg/mod.py `first`\n./pkg/mod.py `first`\n`pkg/../pkg/mod.py` `first`\n"
        self.assertEqual(codepack.pack(spec, self.wt, 10_000), "# pkg/mod.py:6\ndef first(a):\n    return a + 1")

    def test_a_name_pairs_only_with_the_nearest_path_before_it(self):
        (self.wt / "pkg" / "other.py").write_text("def g():\n    pass\n")
        spec = "## What to change\n\nIn `pkg/mod.py` and `pkg/other.py`, update `first` and `g`.\n"
        # `first` pairs with pkg/other.py, where it does not exist: skipped; `g` is found there
        self.assertEqual(codepack.pack(spec, self.wt, 10_000), "# pkg/other.py:1\ndef g():\n    pass")
        spec = "## What to change\n\nIn pkg/other.py and pkg/mod.py, update `first` and `third`.\n"
        self.assertEqual(codepack.pack(spec, self.wt, 10_000),
                         "# pkg/mod.py:6\ndef first(a):\n    return a + 1\n\n# pkg/mod.py:18\ndef third():\n    pass")

    def test_a_heading_may_go_on_after_its_title(self):
        spec = "## What to change (exact places, main@abc)\n\n1. New code in pkg/mod.py `first`.\n"
        self.assertEqual(codepack.pack(spec, self.wt, 10_000), "# pkg/mod.py:6\ndef first(a):\n    return a + 1")

    def test_a_decorated_function_begins_at_its_first_decorator(self):
        (self.wt / "pkg" / "deco.py").write_text(
            "import contextlib\n\n\n@contextlib.contextmanager\n@other(1,\n       2)\ndef lock(path):\n    yield\n")
        out = "# pkg/deco.py:4\n@contextlib.contextmanager\n@other(1,\n       2)\ndef lock(path):\n    yield"
        self.assertEqual(codepack.pack("## What to change\n\n`pkg/deco.py` `lock`\n", self.wt, 10_000), out)

    def test_a_parenthesized_decorator_begins_at_its_at_sign(self):
        (self.wt / "pkg" / "paren.py").write_text(
            "import x\n\n\n@(  # why\n    # not @ here\n    x.deco\n)\n@other\ndef f():\n    pass\n")
        out = "# pkg/paren.py:4\n@(  # why\n    # not @ here\n    x.deco\n)\n@other\ndef f():\n    pass"
        self.assertEqual(codepack.pack("## What to change\n\n`pkg/paren.py` `f`\n", self.wt, 10_000), out)
        (self.wt / "pkg" / "paren2.py").write_text("@(\n    deco\n)\nclass C:\n    pass\n")
        packed = codepack.pack("## What to change\n\n`pkg/paren2.py` `C`\n", self.wt, 10_000)
        self.assertEqual(packed, "# pkg/paren2.py:1\n@(\n    deco\n)\nclass C:\n    pass")
        compile(packed.split("\n", 1)[1], "paren2", "exec")  # the packed fragment is valid Python

    def test_what_is_not_a_name_does_not_break_the_pairing_of_the_names_after_it(self):
        spec = "## What to change\n\npkg/mod.py `--flag`, `2x` and `first`\n"
        self.assertEqual(codepack.pack(spec, self.wt, 10_000), "# pkg/mod.py:6\ndef first(a):\n    return a + 1")

    def test_text_that_is_no_qualifying_reference_packs_nothing(self):
        (self.wt / "pkg" / "mod.py.bak").write_text(MOD)
        for spec in ("## Goal\n\n`pkg/mod.py` `first()`\n",  # `first()` is not a name
                     "## What to change\n\n`pkg/mod.py` `first()`\n",
                     "## What to change\n\npkg/mod.py.bak `first`\n",  # a longer file name holds no path
                     "## What to change\n\npkg/mod.py-old `first`\n",
                     "## What to change\n\nsrc/pkg/mod.pyx `first`\n"):
            with self.subTest(spec=spec):
                self.assertEqual(codepack.pack(spec, self.wt, 10_000), "")
        # a full stop that ends the sentence is not part of the path
        self.assertIn("def first", codepack.pack("## What to change\n\nEdit pkg/mod.py.\n`first`\n", self.wt, 10_000))

    def test_backticks_pair_left_to_right_so_punctuation_between_spans_is_no_name(self):
        first = "# pkg/mod.py:6\ndef first(a):\n    return a + 1"
        third = "# pkg/mod.py:18\ndef third():\n    pass"
        for line in ("`pkg/mod.py`,`first`", "`pkg/mod.py`:`first`", "`pkg/mod.py`;`first`"):
            with self.subTest(line=line):
                self.assertEqual(codepack.pack(f"## What to change\n\n{line}\n", self.wt, 10_000), first)
        spec = "## What to change\n\n`pkg/mod.py`,`first`,`third`\n"
        self.assertEqual(codepack.pack(spec, self.wt, 10_000), first + "\n\n" + third)
        self.assertEqual(codepack.pack("## Goal\n\n`pkg/mod.py` `first`,`third`\n", self.wt, 10_000), first)

    def test_crlf_line_endings_are_packed_as_they_are_in_the_file(self):
        (self.wt / "pkg" / "crlf.py").write_bytes(b"import os\r\n\r\n@deco\r\ndef f():\r\n    return 1\r\n")
        out = codepack.pack("## What to change\n\npkg/crlf.py `f`\n", self.wt, 10_000)
        self.assertEqual(out, "# pkg/crlf.py:3\n@deco\r\ndef f():\r\n    return 1")
        (self.wt / "pkg" / "bom.py").write_bytes(b"\xef\xbb\xbfdef g():\r\n    pass\r\n")
        self.assertEqual(codepack.pack("## What to change\n\npkg/bom.py `g`\n", self.wt, 10_000),
                         "# pkg/bom.py:1\ndef g():\r\n    pass")

    def test_a_symlink_cycle_is_skipped_and_the_rest_is_packed(self):
        (self.wt / "pkg" / "loop.py").symlink_to(self.wt / "pkg" / "loop2.py")
        (self.wt / "pkg" / "loop2.py").symlink_to(self.wt / "pkg" / "loop.py")
        spec = "## What to change\n\npkg/loop.py `first`\npkg/mod.py `first`\n"
        self.assertEqual(codepack.pack(spec, self.wt, 10_000), "# pkg/mod.py:6\ndef first(a):\n    return a + 1")

    def test_a_declared_source_encoding_is_honoured(self):
        (self.wt / "pkg" / "latin.py").write_bytes("# -*- coding: latin-1 -*-\ndef caf():\n    return 'café'\n"
                                                   .encode("latin-1"))
        out = codepack.pack("## What to change\n\npkg/latin.py `caf`\n", self.wt, 10_000)
        self.assertEqual(out, "# pkg/latin.py:2\ndef caf():\n    return 'café'")


class RoundStartTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.wt = Path(self.tmp.name) / "wt"
        (self.wt / "pkg").mkdir(parents=True)
        (self.wt / "pkg" / "mod.py").write_text(MOD)
        env = mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": str(Path(self.tmp.name) / "facts")})
        env.start()
        self.addCleanup(env.stop)

    def _start(self, body, egress=False):
        raw = "---\ntitle: t\nallowed_paths:\n- pkg/mod.py\n---\n" + body
        spec = Spec(title="t", allowed_paths=("pkg/mod.py",), body=body, raw=raw)
        t = SimpleNamespace(worktree=str(self.wt), context={"decisions": []}, contract={"advice": []},
                            implementer_session=None, save=lambda: None)
        cast = SimpleNamespace(implementer=registry.Model(name="impl", runtime="fake", family="f", egress=egress))
        return task._round_start(t, spec, self.wt, self.wt, {}, cast, None, None, None, "CONTEXT\n", [])

    def test_the_pack_goes_into_the_first_prompt_only(self):
        state = self._start("\n## What to change\n\npkg/mod.py `first`\n")
        self.assertNotIn("def first", state.base_prompt)
        self.assertEqual(state.prompt, state.base_prompt + HEADER + "# pkg/mod.py:6\ndef first(a):\n    return a + 1")
        # a follow-up on a runtime that cannot resume is built from base_prompt: no packed source
        self.assertNotIn("def first", task._next_prompt(state.base_prompt, "fix it", False))

    def test_an_implementer_with_egress_gets_todays_prompt_and_nothing_is_packed(self):
        with mock.patch.object(codepack, "pack") as pack:
            state = self._start("\n## What to change\n\npkg/mod.py `first`\n", egress=True)
        pack.assert_not_called()
        self.assertEqual(state.prompt, state.base_prompt)

    def test_a_recast_to_an_implementer_with_egress_drops_the_pack(self):
        state = self._start("\n## What to change\n\npkg/mod.py `first`\n")
        self.assertIn("def first", state.prompt)
        remote = registry.Model(name="remote", runtime="fake", family="g", egress=True)
        sent = self._recast_round(state, remote)
        self.assertIn(HEADER, sent["impl"])
        self.assertIn("def first", sent["impl"])
        self.assertNotIn(HEADER, sent["remote"])
        self.assertNotIn("def first", sent["remote"])
        self.assertTrue(sent["remote"].startswith(state.base_prompt))

    def _recast_round(self, state, replacement):
        """Run one round whose first implementer is out of service and is recast to `replacement`; the prompt
        each model was sent, by name."""
        sent: dict[str, str] = {}
        calls: list[str] = []

        def implement(m, wt, prompt, log, resume=None, pane=None):
            sent[m.name] = prompt
            calls.append(prompt)
            if len(calls) == 1:
                raise agents.AgentError("down", "unavailable")
            raise agents.AgentError("stop here", "agent_error")

        def recast(t, cast, role, err):
            if err.kind not in task.TRANSIENT:
                return False
            cast.implementer = replacement
            return True

        state.t.rounds, state.t.id, state.t.dir = [], "t1", Path(self.tmp.name)
        with mock.patch.object(agents, "implement", implement), mock.patch.object(task, "_recast", recast), \
                mock.patch.object(task, "_step"), mock.patch.object(task.gitutil, "commit_all"), \
                mock.patch.object(task.rexui, "agent_host", return_value=None):
            with self.assertRaises(agents.AgentError):
                task._round_implement(state)
        return sent

    def test_a_recast_to_another_local_implementer_drops_the_pack(self):
        state = self._start("\n## What to change\n\npkg/mod.py `first`\n")
        other = registry.Model(name="other", runtime="fake", family="g", egress=False)
        sent = self._recast_round(state, other)
        self.assertIn("def first", sent["impl"])
        self.assertNotIn(HEADER, sent["other"])
        self.assertNotIn("def first", sent["other"])
        self.assertTrue(sent["other"].startswith(state.base_prompt))

    def test_a_retry_of_the_same_model_drops_the_pack(self):
        state = self._start("\n## What to change\n\npkg/mod.py `first`\n")
        sent = self._recast_round(state, state.cast.implementer)  # recast back to the same model
        self.assertNotIn("def first", sent["impl"])  # the second prompt it was sent
        self.assertTrue(sent["impl"].startswith(state.base_prompt))

    def test_no_references_keep_todays_prompt(self):
        state = self._start("\n## What to change\n\nMake it faster.\n")
        self.assertEqual(state.prompt, state.base_prompt)
        self.assertNotIn("CODE THE SPEC NAMES", state.prompt)
        self.assertEqual(task._traced_prompt(state), state.prompt)

    def test_the_trace_records_the_size_of_the_pack_not_the_source(self):
        state = self._start("\n## What to change\n\npkg/mod.py `first`\n")
        traced = task._traced_prompt(state)
        self.assertNotIn("def first", traced)
        self.assertEqual(traced, state.base_prompt + HEADER + f"[{len(state.prompt) - len(state.base_prompt + HEADER)}"
                                 " characters of repository source, not traced]")
        state.prompt = "a later round's feedback"
        self.assertEqual(task._traced_prompt(state), "a later round's feedback")


if __name__ == "__main__":
    unittest.main()
