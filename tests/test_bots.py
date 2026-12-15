"""agentkit/bots.py: bots are folders the person owns (an AGENTS.md plus a generated one-line CLAUDE.md)."""

import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from agentkit import bots  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"AGEHA_SETTINGS_DIR": str(self.base / "cfg")})
        self.env.start()
        self.root = self.base / "cfg" / "bots"

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def write_bot(self, folder, meta, body="Do the thing.\n") -> Path:
        """An AGENTS.md: `meta` a mapping, raw front matter text, or None (no front matter at all)."""
        d = self.root / folder
        d.mkdir(parents=True, exist_ok=True)
        f = d / "AGENTS.md"
        if meta is None:
            f.write_text(body, encoding="utf-8")
        elif isinstance(meta, str):
            f.write_text(meta, encoding="utf-8")
        else:
            f.write_text("---\n" + yaml.safe_dump(meta, sort_keys=True) + "---\n" + body, encoding="utf-8")
        return f

    def assert_bot_error(self, f, fn) -> None:
        with self.assertRaises(bots.BotError) as ctx:
            fn()
        self.assertIn(str(f), str(ctx.exception))


class EnsureDefaultsTest(Base):
    def test_creates_the_templates_with_memory_and_the_generated_claude_md(self):
        self.assertEqual(bots.ensure_defaults(), ["chief"])
        chief = self.root / "chief"
        self.assertTrue((chief / "memory").is_dir())
        self.assertEqual((chief / "CLAUDE.md").read_text(encoding="utf-8"), "@AGENTS.md\n")
        self.assertEqual((chief / "AGENTS.md").read_text(encoding="utf-8"),
                         (bots.TEMPLATE_DIR / "chief.md").read_text(encoding="utf-8"))

    def test_a_second_call_creates_nothing_keeps_an_edited_agents_md_but_restores_claude_md(self):
        bots.ensure_defaults()
        ag = self.root / "chief" / "AGENTS.md"
        ag.write_text(ag.read_text(encoding="utf-8") + "A line the person added.\n", encoding="utf-8")
        (self.root / "chief" / "CLAUDE.md").write_text("changed\n", encoding="utf-8")
        self.assertEqual(bots.ensure_defaults(), [])
        self.assertTrue(ag.read_text(encoding="utf-8").endswith("A line the person added.\n"))
        self.assertEqual((self.root / "chief" / "CLAUDE.md").read_text(encoding="utf-8"), "@AGENTS.md\n")

    def test_a_deleted_agents_md_is_written_again_and_counts_as_created(self):
        bots.ensure_defaults()
        (self.root / "chief" / "AGENTS.md").unlink()
        self.assertEqual(bots.ensure_defaults(), ["chief"])
        self.assertTrue((self.root / "chief" / "AGENTS.md").is_file())

    def test_a_persons_bot_gets_claude_md_but_no_template_files(self):
        bots.ensure_defaults()
        self.write_bot("my-bot", {"name": "my-bot", "title": "Mine", "role": "custom"})
        bots.ensure_defaults()
        self.assertEqual((self.root / "my-bot" / "CLAUDE.md").read_text(encoding="utf-8"), "@AGENTS.md\n")
        self.assertFalse((self.root / "my-bot" / "memory").exists())

    def test_a_folder_without_agents_md_still_gets_the_generated_claude_md(self):
        # the wrapper belongs to the folder, not to a valid AGENTS.md: a bot folder without one
        # (all() skips it for loading) still gets CLAUDE.md, and stale content is rewritten
        wip = self.root / "wip"
        wip.mkdir(parents=True)
        (wip / "CLAUDE.md").write_text("stale\n", encoding="utf-8")
        bots.ensure_defaults()
        self.assertEqual((wip / "CLAUDE.md").read_text(encoding="utf-8"), "@AGENTS.md\n")

    def test_a_crlf_claude_md_is_restored_to_exactly_lf(self):
        bots.ensure_defaults()
        claude = self.root / "chief" / "CLAUDE.md"
        claude.write_bytes(b"@AGENTS.md\r\n")
        bots.ensure_defaults()
        self.assertEqual(claude.read_bytes(), b"@AGENTS.md\n")

    def test_written_files_have_the_usual_mode(self):
        bots.ensure_defaults()
        chief = self.root / "chief"
        for f in (chief / "AGENTS.md", chief / "CLAUDE.md"):
            self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o644)

    def test_a_save_during_initialization_is_never_overwritten(self):
        # a person's editor saves chief/AGENTS.md after our look but before the link: the mock
        # creates their file and makes the real os.link fail with FileExistsError, so their
        # file stays instead of being replaced by the template
        person = self.root / "chief" / "AGENTS.md"
        person.parent.mkdir(parents=True)
        real_link = os.link

        def save_and_fail(src, dst):
            Path(dst).write_text("The person's own bot.\n", encoding="utf-8")
            real_link(src, dst)  # now fails: the person's file exists

        with mock.patch("os.link", side_effect=save_and_fail):
            self.assertEqual(bots.ensure_defaults(), [])
        self.assertEqual(person.read_text(encoding="utf-8"), "The person's own bot.\n")
        # nothing but the person's file and the generated pieces: no leftover temp file
        self.assertEqual(sorted(p.name for p in person.parent.iterdir()), ["AGENTS.md", "CLAUDE.md", "memory"])

    def test_a_reader_never_sees_an_empty_agents_md(self):
        # while the template is being written, AGENTS.md must either not exist yet or hold the
        # whole template: it is fully written to a temp file and linked into place, never opened
        # empty and filled
        chief = self.root / "chief"
        chief.mkdir(parents=True)
        template = (bots.TEMPLATE_DIR / "chief.md").read_text(encoding="utf-8")
        real_link = os.link

        def link_and_peek(src, dst):
            real_link(src, dst)
            self.assertEqual(Path(dst).read_text(encoding="utf-8"), template)

        with mock.patch("os.link", side_effect=link_and_peek):
            self.assertEqual(bots.ensure_defaults(), ["chief"])

    def test_a_second_call_needs_no_write_access_when_everything_is_in_place(self):
        # an already initialized bot folder in a read-only directory: a later call must not
        # even attempt a write there, so it succeeds instead of raising PermissionError
        bots.ensure_defaults()
        chief = self.root / "chief"
        os.chmod(chief, stat.S_IREAD | stat.S_IEXEC)
        try:
            self.assertEqual(bots.ensure_defaults(), [])
        finally:
            os.chmod(chief, stat.S_IREAD | stat.S_IWRITE | stat.S_IEXEC)  # so cleanup can remove it
        self.assertTrue((chief / "AGENTS.md").is_file())
        self.assertEqual((chief / "CLAUDE.md").read_text(encoding="utf-8"), "@AGENTS.md\n")


class LoadTest(Base):
    def test_load_reads_the_template(self):
        bots.ensure_defaults()
        b = bots.load("chief")
        self.assertEqual((b.name, b.title, b.role, b.tools), ("chief", "chief of staff", "chief", "read"))
        self.assertEqual(b.needs, {})
        self.assertIn("chief of staff", b.instructions)
        self.assertEqual(b.dir, self.root / "chief")

    def test_tools_and_needs_default_when_omitted_and_needs_round_trips(self):
        self.write_bot("b1", {"name": "b1", "title": "T", "role": "custom"})
        b = bots.load("b1")
        self.assertEqual((b.tools, b.needs), ("none", {}))
        self.write_bot("b2", {"name": "b2", "title": "T", "role": "custom",
                              "needs": {"reasoning": 2, "tool_use": 3}})
        self.assertEqual(bots.load("b2").needs, {"reasoning": 2, "tool_use": 3})

    def test_load_names_the_expected_path_when_there_is_no_bot(self):
        f = self.root / "ghost" / "AGENTS.md"
        self.assert_bot_error(f, lambda: bots.load("ghost"))

    def test_load_rejects_names_that_cannot_be_folders_naming_the_expected_file(self):
        for name in ("../x", "UPPER", "a" * 25):
            self.assert_bot_error(self.root / name / "AGENTS.md", lambda: bots.load(name))


class InvalidTest(Base):
    def check(self, meta, body="Do the thing.\n", folder="b1"):
        f = self.write_bot(folder, meta, body)
        self.assert_bot_error(f, lambda: bots.load(folder))
        self.assert_bot_error(f, bots.all)

    def test_no_front_matter(self):
        self.check(None)

    def test_unclosed_front_matter(self):
        self.check("---\nname: b1\ntitle: T\nrole: custom\n")

    def test_the_closing_fence_must_be_a_line_of_exactly_three_dashes(self):
        self.check("---\nname: b1\ntitle: T\nrole: custom\n----\nDo the thing.\n")
        self.check("---\nname: b1\ntitle: T\nrole: custom\n---not-a-fence\n")

    def test_broken_yaml(self):
        self.check("---\nname: [unclosed\n---\nDo the thing.\n")

    def test_an_impossible_date_in_front_matter_is_a_bot_error_naming_the_file(self):
        # PyYAML raises a bare ValueError (not a YAMLError) for impossible timestamps
        self.check("---\nname: b1\ntitle: T\nrole: custom\nwhen: 2026-02-31\n---\nDo the thing.\n")

    def test_front_matter_that_is_not_a_mapping(self):
        self.check("---\n- a\n- b\n---\nDo the thing.\n")

    def test_name_that_does_not_fit(self):
        self.check({"name": "B1", "title": "T", "role": "custom"})
        self.check({"name": "a" * 25, "title": "T", "role": "custom"})

    def test_name_not_matching_the_folder(self):
        self.check({"name": "b1", "title": "T", "role": "custom"}, folder="other")

    def test_title_missing_or_blank(self):
        self.check({"name": "b1", "role": "custom"})
        self.check({"name": "b1", "title": "   ", "role": "custom"})

    def test_unknown_role(self):
        self.check({"name": "b1", "title": "T", "role": "wizard"})

    def test_unknown_tools(self):
        self.check({"name": "b1", "title": "T", "role": "custom", "tools": "write"})

    def test_unknown_front_matter_key(self):
        self.check({"name": "b1", "title": "T", "role": "custom", "mood": "calm"})

    def test_needs_unknown_trait_or_not_an_integer(self):
        for needs in ({"warp": 1}, {"cost": 1}, {"proxy_port": 3}, {"reasoning": "2"}, {"reasoning": True}):
            self.check({"name": "b1", "title": "T", "role": "custom", "needs": needs})

    def test_needs_that_is_not_a_mapping(self):
        self.check({"name": "b1", "title": "T", "role": "custom", "needs": [1, 2]})

    def test_empty_body(self):
        self.check({"name": "b1", "title": "T", "role": "custom"}, body="   \n")

    def test_unknown_keys_of_mixed_yaml_types_are_an_error_not_a_crash(self):
        # unquoted `on` and a numeric-looking value: PyYAML 1.1 parses the key as a bool
        self.check("---\non: true\nextra: 1\n---\nDo the thing.\n")

    def test_an_invalid_explicitly_tagged_value_is_a_bot_error_naming_the_file(self):
        # PyYAML raises a bare KeyError (not a YAMLError) constructing !!bool from a non-boolean
        self.check("---\nname: !!bool x\n---\nDo the thing.\n")

    def test_invalid_utf8_is_a_bot_error_naming_the_file(self):
        d = self.root / "b1"
        d.mkdir(parents=True, exist_ok=True)
        f = d / "AGENTS.md"
        f.write_bytes(b"---\nname: b1\ntitle: T\nrole: custom\n---\ncaf\xe9\n")
        self.assert_bot_error(f, lambda: bots.load("b1"))
        self.assert_bot_error(f, bots.all)

    def test_a_utf8_bom_before_the_front_matter_is_accepted(self):
        self.write_bot("b1", {"name": "b1", "title": "T", "role": "custom"})
        f = self.root / "b1" / "AGENTS.md"
        f.write_bytes(b"\xef\xbb\xbf" + f.read_bytes())
        self.assertEqual(bots.load("b1").title, "T")

    def test_falsy_non_mapping_front_matter_says_it_is_not_a_mapping(self):
        for meta in ("[]", "0", "false"):
            f = self.write_bot("b1", "---\n" + meta + "\n---\nDo the thing.\n")
            with self.assertRaises(bots.BotError) as ctx:
                bots.load("b1")
            self.assertIn(str(f), str(ctx.exception))
            self.assertIn("must be a mapping", str(ctx.exception))


class AllTest(Base):
    def test_sorted_and_a_folder_without_agents_md_is_skipped(self):
        self.write_bot("zeta", {"name": "zeta", "title": "Z", "role": "custom"})
        self.write_bot("alpha", {"name": "alpha", "title": "A", "role": "custom"})
        (self.root / "empty").mkdir()
        self.assertEqual([b.name for b in bots.all()], ["alpha", "zeta"])

    def test_no_bots_dir_is_empty(self):
        self.assertEqual(bots.all(), [])

    def test_an_invalid_bot_is_an_error(self):
        f = self.write_bot("b1", {"name": "b1", "role": "custom"})
        self.assert_bot_error(f, bots.all)


if __name__ == "__main__":
    unittest.main()


class OwnsAndTriggersTest(Base):
    META = {"name": "editor", "title": "Editor", "role": "custom"}

    def test_g1_valid_owns_and_triggers_load(self):
        self.write_bot("editor", {**self.META, "owns": ["load_budget", "memory_tidy"],
                                  "triggers": ["daily", "weekly", "event:load_budget"]})
        b = bots.load("editor")
        self.assertEqual(b.owns, ("load_budget", "memory_tidy"))
        self.assertEqual(b.triggers, ("daily", "weekly", "event:load_budget"))

    def test_g1_without_them_the_tuples_are_empty(self):
        self.write_bot("editor", self.META)
        b = bots.load("editor")
        self.assertEqual((b.owns, b.triggers), ((), ()))

    def test_g1_bad_values_name_the_key(self):
        cases = [("owns", "load_budget"), ("owns", ["Bad-Kind"]), ("owns", [1]), ("owns", ["a" * 33]),
                 ("triggers", "daily"), ("triggers", ["hourly"]), ("triggers", ["event:"]),
                 ("triggers", ["event:Bad"]), ("triggers", [None])]
        for key, value in cases:
            with self.subTest(key=key, value=value):
                f = self.write_bot("editor", {**self.META, key: value})
                with self.assertRaises(bots.BotError) as ctx:
                    bots.load("editor")
                self.assertIn(str(f), str(ctx.exception))
                self.assertIn(key, str(ctx.exception))

    def test_owner_is_the_first_bot_by_name_owning_the_kind(self):
        self.write_bot("beta", {"name": "beta", "title": "B", "role": "custom", "owns": ["chore"]})
        self.write_bot("alpha", {"name": "alpha", "title": "A", "role": "custom", "owns": ["chore", "other"]})
        self.assertEqual(bots.owner("chore").name, "alpha")
        self.assertEqual(bots.owner("other").name, "alpha")
        self.assertIsNone(bots.owner("nobody"))


class InputsTest(Base):
    META = {"name": "editor", "title": "Editor", "role": "custom"}

    def test_g2_inputs_load_and_default_to_none(self):
        self.write_bot("editor", {**self.META, "inputs": ["hygiene", "issues", "roadmap", "record"]})
        self.assertEqual(bots.load("editor").inputs, ("hygiene", "issues", "roadmap", "record"))
        self.write_bot("editor", self.META)
        self.assertEqual(bots.load("editor").inputs, ())

    def test_g2_unknown_input_names_the_key(self):
        for value in (["home"], "hygiene", [None]):
            with self.subTest(value=value):
                f = self.write_bot("editor", {**self.META, "inputs": value})
                with self.assertRaises(bots.BotError) as ctx:
                    bots.load("editor")
                self.assertIn(str(f), str(ctx.exception))
                self.assertIn("inputs", str(ctx.exception))
