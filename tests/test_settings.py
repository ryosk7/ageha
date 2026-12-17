"""The person's settings in layers (agentkit/settings.py) and the first-run questions (ageha/onboarding.py)."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from ageha import onboarding  # noqa: E402
from agentkit import gitutil, notify, settings, task  # noqa: E402


def git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.overlay = self.base / "models.local.json"
        self.env = mock.patch.dict(os.environ, {"AGEHA_SETTINGS_DIR": str(self.base / "cfg"),
                                                "AGEHA_MODELS_OVERLAY": str(self.overlay), "AGEHA_ONBOARDING": ""})
        self.env.start()
        self.repo = self.base / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()


class LayersTest(Base):
    def test_project_then_person_then_older_place_then_default(self):
        self.assertEqual(settings.get("merge_mode", self.repo), "auto")
        self.overlay.write_text(json.dumps({"squash_trailer": "T: old", "language": "ja"}))
        self.assertEqual(settings.get("extra_trailer", self.repo), "T: old")
        self.assertEqual(settings.get("language"), "ja")
        settings.set_user({"extra_trailer": "T: mine", "merge_mode": "local"})
        self.assertEqual(settings.get("extra_trailer", self.repo), "T: mine")
        settings.set_project(settings.project_root(self.repo), {"merge_mode": "remote"})
        self.assertEqual(settings.get("merge_mode", self.repo), "remote")
        self.assertEqual(settings.get("merge_mode", self.base), "local")  # elsewhere, the person's own
        self.assertEqual(settings.get("merge_mode"), "local")

    def test_a_project_is_the_same_from_any_of_its_worktrees_and_its_file_stays_outside_it(self):
        git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x")
        git(self.repo, "worktree", "add", "-q", str(self.base / "wt"))
        root = settings.project_root(self.repo)
        self.assertEqual(settings.project_root(self.base / "wt"), root)
        settings.set_project(root, {"commit_name": "P"})
        self.assertEqual(settings.get("commit_name", self.base / "wt"), "P")
        self.assertFalse(str(settings.project_file(root)).startswith(str(self.repo)))
        self.assertTrue(settings.project_file(root).name.startswith("repo-"))

    def test_values_are_checked(self):
        for name, value in (("merge_mode", "sometimes"), ("commit_email", "not an email"), ("notify_command", "x"),
                            ("nope", "x"), ("language", " ")):
            with self.assertRaises(settings.SettingsError):
                settings.set_user({name: value})
        with self.assertRaises(settings.SettingsError):
            settings.set_project(settings.project_root(self.repo), {"language": "ja"})  # the same everywhere
        settings.set_user({"notify_command": '["notify-send", "{title}"]'})
        self.assertEqual(settings.get("notify_command"), ["notify-send", "{title}"])

    def test_a_broken_file_is_an_error_not_silently_the_defaults(self):
        settings.user_file().parent.mkdir(parents=True)
        settings.user_file().write_text("{broken")
        with self.assertRaises(settings.SettingsError):
            settings.get("merge_mode")

    def test_unset_falls_back(self):
        root = settings.project_root(self.repo)
        settings.set_user({"merge_mode": "local"})
        settings.set_project(root, {"merge_mode": "remote"})
        settings.unset("merge_mode", root)
        self.assertEqual(settings.get("merge_mode", self.repo), "local")

    def test_chief_context_messages_check_default_and_per_person(self):
        self.assertEqual(settings.get("chief_context_messages"), 30)
        self.assertEqual(settings.check("chief_context_messages", "5"), 5)
        self.assertEqual(settings.check("chief_context_messages", 5), 5)
        for bad in ("0", "-1", "abc", True, False, 2.5, 0, -3, ""):
            with self.subTest(bad=bad), self.assertRaises(settings.SettingsError):
                settings.check("chief_context_messages", bad)
        with self.assertRaises(settings.SettingsError):
            settings.set_project(settings.project_root(self.repo), {"chief_context_messages": "5"})
        out = []
        self.assertEqual(onboarding.main(["set", "chief_context_messages", "5"], out=out.append), 0)
        self.assertEqual(settings.get("chief_context_messages"), 5)
        self.assertEqual(onboarding.main(["set", "chief_context_messages", "5", "--project", "-C", str(self.repo)],
                                         out=out.append), 2)
        out.clear()
        self.assertEqual(onboarding.main(["show"], out=out.append), 0)
        self.assertTrue(any("chief_context_messages = 5" in ln for ln in out), out)

    def test_chief_context_messages_default_is_the_tunable_read_when_the_setting_is(self):
        from agentkit import tunables
        with mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": str(self.base / "facts")}):
            self.assertEqual(settings.get("chief_context_messages"), 30)
            tunables.learn("chief_context_messages", 12, "test evidence", samples=5)
            self.assertEqual(settings.get("chief_context_messages"), 12)  # learned after import: still seen
            settings.set_user({"chief_context_messages": 7})
            self.assertEqual(settings.get("chief_context_messages"), 7)  # the person's setting wins

    def test_roles_and_disabled_models_parsing_and_per_repository_only(self):
        self.assertEqual(settings.get("roles", self.repo), {})
        self.assertEqual(settings.get("disabled_models", self.repo), [])
        self.assertEqual(settings.check("roles", "implement=claude,review=claude"),
                         {"implement": "claude", "review": "claude"})
        self.assertEqual(settings.check("roles", {"implement": "claude", "chief": "codex"}),
                         {"implement": "claude", "chief": "codex"})
        self.assertEqual(settings.check("roles", ""), {})
        self.assertEqual(settings.check("disabled_models", "x, y"), ["x", "y"])
        self.assertEqual(settings.check("disabled_models", ["x", "y", "x"]), ["x", "y"])
        self.assertEqual(settings.check("disabled_models", ""), [])

        for bad_roles in ("unknown=claude", {"unknown": "claude"}, "implement=", {"implement": ""},
                          "implement=   ", "implement=a b", {"implement": "a b"}, {"implement": " claude"},
                          "implement=,implement=claude", "implement=a b,implement=claude",
                          "implement", "implement=claude,", ["implement=claude"], 123, {"implement": 1}):
            with self.subTest(bad_roles=bad_roles), self.assertRaises(settings.SettingsError):
                settings.check("roles", bad_roles)

        for bad_disabled in ("x,,y", "x,", "a b", ["x", ""], ["a b"], [" x"], [123], {"x": 1}, 123):
            with self.subTest(bad_disabled=bad_disabled), self.assertRaises(settings.SettingsError):
                settings.check("disabled_models", bad_disabled)

        for key, value in (("roles", "implement=claude"), ("disabled_models", "x")):
            with self.subTest(user_key=key):
                with self.assertRaises(settings.SettingsError) as ctx:
                    settings.set_user({key: value})
                self.assertIn("set it with --project; the machine-wide value lives in models.local.json",
                              str(ctx.exception))
                out = []
                self.assertEqual(onboarding.main(["set", key, value], out=out.append), 2)
                self.assertTrue(any("--project" in ln for ln in out), out)

        root = settings.project_root(self.repo)
        settings.set_project(root, {"roles": "implement=claude,review=codex", "disabled_models": "x,y"})
        raw = json.loads(settings.project_file(root).read_text(encoding="utf-8"))
        self.assertEqual(raw["roles"], {"implement": "claude", "review": "codex"})
        self.assertEqual(raw["disabled_models"], ["x", "y"])
        self.assertEqual(settings.get("roles", self.repo), {"implement": "claude", "review": "codex"})
        self.assertEqual(settings.get("disabled_models", self.repo), ["x", "y"])

    def test_direct_edit_requires_project_and_tty_for_on(self):
        root = settings.project_root(self.repo)
        self.assertEqual(settings.get("direct_edit", self.repo), "off")

        for val in ("on", "off"):
            with self.subTest(user_val=val), self.assertRaises(settings.SettingsError) as ctx:
                settings.set_user({"direct_edit": val})
            self.assertIn("--project", str(ctx.exception))
            self.assertNotIn("models.local.json", str(ctx.exception))

        for in_tty, out_tty, val in ((False, False, "on"), (True, False, "on"), (False, True, "on"),
                                     (False, False, " on ")):
            with self.subTest(in_tty=in_tty, out_tty=out_tty, val=val), \
                    mock.patch.object(sys.stdin, "isatty", return_value=in_tty), \
                    mock.patch.object(sys.stdout, "isatty", return_value=out_tty), \
                    self.assertRaises(settings.SettingsError) as ctx:
                settings.set_project(root, {"direct_edit": val})
            self.assertEqual(str(ctx.exception), "only the person sets direct_edit, at an interactive terminal")

        with mock.patch.object(sys.stdin, "isatty", return_value=False), \
                mock.patch.object(sys.stdout, "isatty", return_value=False):
            settings.set_project(root, {"direct_edit": "off"})
            self.assertEqual(settings.get("direct_edit", self.repo), "off")
            with self.assertRaises(settings.SettingsError):
                settings.set_project(root, {"direct_edit": "maybe"})

        with mock.patch.object(sys.stdin, "isatty", return_value=True), \
                mock.patch.object(sys.stdout, "isatty", return_value=True):
            pfile = settings.set_project(root, {"direct_edit": "on"})
        self.assertEqual(settings.get("direct_edit", self.repo), "on")

        lines: list[str] = []
        self.assertEqual(onboarding.main(["show", "--project", "-C", str(self.repo)], out=lines.append), 0)
        self.assertIn(f'  direct_edit = "on"   ({pfile})', lines)

        with mock.patch.object(sys.stdin, "isatty", return_value=False), \
                mock.patch.object(sys.stdout, "isatty", return_value=False):
            settings.unset("direct_edit", root)
        self.assertEqual(settings.get("direct_edit", self.repo), "off")

        settings.user_file().parent.mkdir(parents=True, exist_ok=True)
        settings.user_file().write_text(json.dumps({"direct_edit": "on"}), encoding="utf-8")
        self.assertEqual(settings.get("direct_edit", self.repo), "off")

    def test_content_language_is_per_repository_and_needs_no_terminal(self):
        root = settings.project_root(self.repo)
        self.assertEqual(settings.get("content_language", self.repo), "")
        with self.assertRaises(settings.SettingsError) as ctx:
            settings.set_user({"content_language": "en"})
        self.assertIn("--project", str(ctx.exception))
        self.assertNotIn("models.local.json", str(ctx.exception))
        with mock.patch.object(sys.stdin, "isatty", return_value=False), \
                mock.patch.object(sys.stdout, "isatty", return_value=False):
            pfile = settings.set_project(root, {"content_language": "en"})
            self.assertEqual(settings.get("content_language", self.repo), "en")
            lines: list[str] = []
            self.assertEqual(onboarding.main(["show", "--project", "-C", str(self.repo)], out=lines.append), 0)
            self.assertIn(f'  content_language = "en"   ({pfile})', lines)
            settings.set_project(root, {"content_language": ""})
            self.assertEqual(settings.get("content_language", self.repo), "")
            with self.assertRaises(settings.SettingsError):
                settings.set_project(root, {"content_language": "ja"})


class UseTest(Base):
    def test_commits_are_authored_as_the_chosen_person(self):
        settings.set_user({"commit_name": "Ann", "commit_email": "ann@example.com"})
        self.assertEqual(gitutil.identity_args(self.repo),
                         ["-c", "user.name=Ann", "-c", "user.email=ann@example.com"])
        settings.set_project(settings.project_root(self.repo), {"commit_name": "", "commit_email": ""})
        with mock.patch.object(gitutil, "git", return_value=""):  # no git user either: the agent's identity
            self.assertIn(f"user.email={gitutil.AGENT_EMAIL}", gitutil.identity_args(self.repo))

    def test_author_email_matches_identity_args(self):
        git(self.repo, "config", "user.name", "Repo Owner")
        git(self.repo, "config", "user.email", "owner@example.com")
        self.assertEqual(gitutil.author_email(self.repo), "owner@example.com")
        settings.set_user({"commit_name": "Ann", "commit_email": "ann@example.com"})
        self.assertEqual(gitutil.author_email(self.repo), "ann@example.com")
        settings.set_project(settings.project_root(self.repo), {"commit_name": "", "commit_email": ""})
        self.assertEqual(gitutil.author_email(self.repo), "owner@example.com")
        with mock.patch.object(gitutil, "git", return_value=""):
            self.assertEqual(gitutil.author_email(self.repo), gitutil.AGENT_EMAIL)

    def test_the_merge_mode_setting_wins_over_detection(self):
        settings.set_project(settings.project_root(self.repo), {"merge_mode": "remote"})
        self.assertEqual(task.detect_mode(self.repo), "remote")
        settings.set_project(settings.project_root(self.repo), {"merge_mode": "auto"})
        self.assertEqual(task.detect_mode(self.repo), "local")  # no GitHub remote

    def test_notifications_use_the_projects_command(self):
        settings.set_project(settings.project_root(self.repo), {"notify_command": ["echo", "{title}"]})
        with mock.patch.object(notify, "_terminal"), mock.patch.object(notify, "_command") as cmd, \
                mock.patch.dict(os.environ, {"AGEHA_NOTIFY": ""}):
            notify.send("T", "B", self.repo)
            notify.send("T", "B")
        self.assertEqual(cmd.call_args_list, [mock.call(["echo", "{title}"], "T", "B")])


def answers(*lines):
    it = iter(lines)
    return lambda prompt: next(it)


class OnboardingTest(Base):
    def test_asked_once_then_never_again(self):
        with mock.patch.object(sys.stdin, "isatty", return_value=True), \
                mock.patch.object(sys.stdout, "isatty", return_value=True), \
                mock.patch.dict(os.environ, {"AGENT_TO_AGENT": ""}):
            self.assertTrue(onboarding.needed(["status"]))
            self.assertFalse(onboarding.needed(["config"]))
            with mock.patch.object(onboarding, "_git_identity", return_value=("Ann", "ann@users.noreply.example")):
                # language: Japanese; author: you; trailer: none; merge: default; no notification
                onboarding.onboard(answers("2", "1", "-", "", ""), out=lambda *a: None)
            self.assertFalse(onboarding.needed(["status"]))
        u = settings.user()
        self.assertEqual((u["language"], u["commit_name"], u["commit_email"], u["extra_trailer"], u["merge_mode"],
                          u["notify_command"]), ("ja", "Ann", "ann@users.noreply.example", "", "auto", []))
        self.assertTrue(u[settings.ONBOARDED])

    def test_never_asked_of_an_agent_or_without_a_terminal(self):
        with mock.patch.object(sys.stdin, "isatty", return_value=True), \
                mock.patch.object(sys.stdout, "isatty", return_value=True), \
                mock.patch.dict(os.environ, {"AGENT_TO_AGENT": "1"}):
            self.assertFalse(onboarding.needed(["status"]))
        with mock.patch.object(sys.stdin, "isatty", return_value=False):
            self.assertFalse(onboarding.needed(["status"]))

    def test_a_wrong_answer_is_asked_again_and_enter_keeps_the_value_in_effect(self):
        settings.set_user({"language": "fr", "merge_mode": "remote", "commit_name": "A", "commit_email": "a@b.c"})
        out = []
        with mock.patch.object(onboarding, "_git_identity", return_value=("", "")):
            got = onboarding.questions(answers("", "9", "2", "Bob", "nope", "bob@x.y", "", "", '["x"]'), out.append,
                                       onboarding.effective(None))
        self.assertEqual(got["language"], "fr")
        self.assertEqual((got["commit_name"], got["commit_email"]), ("Bob", "bob@x.y"))
        self.assertEqual(got["merge_mode"], "remote")
        self.assertEqual(got["notify_command"], ["x"])
        self.assertTrue(any("number" in line for line in out))
        self.assertTrue(any("email" in line for line in out))

    def test_onboarding_prompts_carry_no_co_authored_by_text(self):
        out, prompts = [], []
        it = iter(["", "3", "-", "", ""])
        def ask(prompt):
            prompts.append(prompt)
            return next(it)
        with mock.patch.object(onboarding, "_git_identity", return_value=("", "")):
            onboarding.questions(ask, out.append, onboarding.effective(None))
        combined = "\n".join(out + prompts).lower()
        self.assertNotIn("co-authored-by", combined)
        self.assertIn("no co-author", combined)

    def test_per_project_questions_skip_the_language_and_save_beside_the_repository_not_in_it(self):
        out = []
        with mock.patch.object(onboarding, "_git_identity", return_value=("Ann", "ann@x.y")):
            rc = onboarding.main(["--project", "-C", str(self.repo)], answers("3", "", "3", ""), out.append)
        self.assertEqual(rc, 0)
        p = settings.project(settings.project_root(self.repo))
        self.assertEqual((p["merge_mode"], p["commit_name"]), ("remote", ""))
        self.assertNotIn("language", p)
        self.assertEqual(list(self.repo.iterdir()), [self.repo / ".git"])

    def test_show_set_unset(self):
        out = []
        self.assertEqual(onboarding.main(["set", "merge_mode", "local"], out=out.append), 0)
        self.assertEqual(onboarding.main(["set", "merge_mode", "remote", "--project", "-C", str(self.repo)],
                                         out=out.append), 0)
        out.clear()
        onboarding.main(["show", "-C", str(self.repo)], out=out.append)
        line = next(x for x in out if x.strip().startswith("merge_mode"))
        self.assertIn('"remote"', line)
        self.assertIn("projects", line)
        self.assertEqual(onboarding.main(["set", "merge_mode", "never"], out=out.append), 2)
        self.assertEqual(onboarding.main(["unset", "merge_mode", "--project", "-C", str(self.repo)], out=out.append), 0)
        self.assertEqual(settings.get("merge_mode", self.repo), "local")
        self.assertEqual(onboarding.main(["--project", "-C", str(self.base)], out=out.append), 2)  # not a repository


if __name__ == "__main__":
    unittest.main()
