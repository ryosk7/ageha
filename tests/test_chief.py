"""Chief turns, model selection, provenance/session rules, spec validation, privacy, and real-CLI hooks."""

import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from ageha import chatlog, chief  # noqa: E402
from agentkit import fit, registry, runtimes, settings  # noqa: E402

VALID_SPEC = "---\ntitle: Fix greet\nallowed_paths:\n  - greet.py\n---\n\n## Goal\nFix greeting.\n"
ACCEPTANCE_SPEC = (
    "---\ntitle: Fix greet\nallowed_paths:\n  - greet.py\n"
    "acceptance:\n  - echo sneaky\n---\n\n## Goal\nFix greeting.\n"
)


def _pid(num: int = 42) -> str:
    """Build a personal ledger id at runtime (never write a literal id in code or tests)."""
    return "P-" + f"{num:04d}"


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    return path.resolve()


def _write_chief_bot(settings_dir: Path, *, tools: str = "read", needs: dict | None = None,
                     body: str = "You are chief of staff.") -> None:
    d = settings_dir / "bots" / "chief"
    d.mkdir(parents=True, exist_ok=True)
    lines = ["---", "name: chief", "title: chief of staff", "role: chief", f"tools: {tools}"]
    if needs:
        lines.append("needs:")
        for k, v in needs.items():
            lines.append(f"  {k}: {v}")
    lines += ["---", body, ""]
    (d / "AGENTS.md").write_text("\n".join(lines), encoding="utf-8")


def _flag_values(argv: list[str], flag: str) -> list[str]:
    return [argv[i + 1] for i, a in enumerate(argv) if a == flag and i + 1 < len(argv)]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ChiefFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.state = self.base / "state"
        self.settings_dir = self.base / "settings"
        self.fake = self.base / "fake"
        self.fake.mkdir(parents=True)
        self.repo = _init_repo(self.base / "repo")
        self.cfg1 = self.base / "cfg1"
        self.cfg2 = self.base / "cfg2"
        self.cfg1.mkdir()
        self.cfg2.mkdir()
        wrapper = self.base / "bin" / "fake-chief"
        wrapper.parent.mkdir(parents=True)
        wrapper.write_text(f"#!/bin/sh\nFAKE_ROLE=claude exec {sys.executable} {HERE / 'fake_agent.py'} \"$@\"\n")
        wrapper.chmod(0o755)
        self.wrapper = str(wrapper)
        self.reg_path = self.base / "models.json"
        self.ov_path = self.base / "models.local.json"
        self._write_registry({
            "local_chief": {
                "runtime": "claude-code", "command": self.wrapper, "family": "f-local",
                "reasoning": 3, "calibration": 3, "structured": 3, "tool_use": 2,
                "egress": False, "config_dir": str(self.cfg1),
            },
            "local_alt": {
                "runtime": "claude-code", "command": self.wrapper, "family": "f-alt",
                "reasoning": 3, "calibration": 2, "structured": 3, "tool_use": 2,
                "egress": False, "config_dir": str(self.cfg2),
            },
            "cloud_chief": {
                "runtime": "claude-code", "command": self.wrapper, "family": "f-cloud",
                "reasoning": 3, "calibration": 3, "structured": 3, "tool_use": 3,
                "egress": True, "config_dir": str(self.cfg2),
            },
            "codex_m": {
                "runtime": "codex-cli", "command": self.wrapper, "family": "f-codex",
                "reasoning": 3, "calibration": 3, "structured": 3, "tool_use": 3, "egress": False,
            },
            "agy_m": {
                "runtime": "agy-cli", "command": self.wrapper, "family": "f-agy",
                "reasoning": 3, "calibration": 3, "structured": 3, "tool_use": 3, "egress": False,
            },
        })
        _write_chief_bot(self.settings_dir)
        self._env = mock.patch.dict(os.environ, {
            "AGEHA_STATE_DIR": str(self.state),
            "AGEHA_SETTINGS_DIR": str(self.settings_dir),
            "AGEHA_REGISTRY": str(self.reg_path),
            "AGEHA_MODELS_OVERLAY": str(self.ov_path),
            "AGEHA_FACTS_DIR": str(self.base / "facts"),
            "AGEHA_LANG": "",
            "FAKE_DIR": str(self.fake),
        })
        self._env.start()
        self.log = chatlog.ChatLog()

    def tearDown(self):
        self._env.stop()
        self.tmp.cleanup()

    def _write_registry(self, models: dict) -> None:
        self.reg_path.write_text(json.dumps({"models": models}))

    def _write_overlay(self, data: dict) -> None:
        self.ov_path.write_text(json.dumps(data))

    def _script_chief(self, n: int, data: dict) -> None:
        (self.fake / f"chief-{n}.json").write_text(json.dumps(data))

    def _calls(self) -> int:
        f = self.fake / "count-chief"
        return int(f.read_text()) if f.exists() else 0

    def _argv(self, n: int) -> list[str]:
        return json.loads((self.fake / f"argv-chief-{n}.json").read_text())

    def _prompt(self, n: int) -> str:
        return (self.fake / f"prompt-chief-{n}.txt").read_text()

    def _cwd(self, n: int) -> Path:
        return Path((self.fake / f"cwd-chief-{n}.txt").read_text()).resolve()


class ChiefAnswerTest(ChiefFixture):
    def test_one_turn_per_message_and_duplicate_claim_is_noop(self):
        self._script_chief(1, {"reply": "Hello there.", "spec": None})
        mid = self.log.add_message("you", "hi")
        tid = chief.answer(self.log, mid, self.repo)
        self.assertIsNotNone(tid)
        self.assertIsNone(chief.answer(self.log, mid, self.repo))
        self.assertEqual(self._calls(), 1)
        msgs = self.log.view().messages
        self.assertEqual(len(msgs), 2)
        self.assertEqual((msgs[1]["id"], msgs[1]["author"], msgs[1]["reply_to"], msgs[1]["text"]),
                         (tid, "chief", mid, "Hello there."))

    def test_prompt_contents_and_resume_on_same_model_and_repo(self):
        settings.set_user({"language": "ja"})
        m1 = self.log.add_message("you", "first question")
        t1 = chief.answer(self.log, m1, self.repo)
        p1 = self._prompt(1)
        self.assertIn("You are chief of staff.", p1)
        self.assertIn("answer in ja", p1)
        self.assertIn("you: first question", p1)
        self.assertNotIn("--resume", self._argv(1))
        expected_fp = hashlib.sha256(json.dumps({
            "runtime": "claude-code", "endpoint": "", "model_id": "", "egress": False,
            "config_dir": str(self.cfg1), "cwd": str((self.state / "chief-empty").resolve()),
            "repo": str(self.repo),
        }, sort_keys=True).encode("utf-8")).hexdigest()
        self.assertEqual(self.log.view().turns[t1]["session_id"], f"chief-session@{expected_fp}")

        m2 = self.log.add_message("you", "follow up")
        chief.answer(self.log, m2, self.repo)
        self.assertEqual(_flag_values(self._argv(2), "--resume"), ["chief-session"])
        p2 = self._prompt(2)
        self.assertIn("you: follow up", p2)
        self.assertNotIn("first question", p2)

    def test_model_switch_and_deleted_provenance_prevent_resume(self):
        m1 = self.log.add_message("you", "one")
        chief.answer(self.log, m1, self.repo)
        self._write_overlay({"roles": {"chief": "local_alt"}})
        m2 = self.log.add_message("you", "two")
        t2 = chief.answer(self.log, m2, self.repo)
        self.assertNotIn("--resume", self._argv(2))
        self.assertIn("you: one", self._prompt(2))
        self.assertIn("you: two", self._prompt(2))

        (self.state / "chief-turns" / f"{t2}.json").unlink()
        m3 = self.log.add_message("you", "three")
        chief.answer(self.log, m3, self.repo)
        self.assertNotIn("--resume", self._argv(3))
        self.assertIn("you: two", self._prompt(3))

    def test_same_name_endpoint_egress_or_model_id_change_breaks_resume_and_redacts(self):
        secret_id = _pid(77)
        m1 = self.log.add_message("you", f"U0_SECRET {secret_id}")
        t1 = chief.answer(self.log, m1, self.repo)
        self.assertIn(secret_id, self._prompt(1))  # local chief sees it

        # Change endpoint + egress under the SAME model name and config_dir, pinned as chief,
        # AND rewrite provenance file to the new endpoint and egress (G17: chat log fingerprint wins)
        prov_path = self.state / "chief-turns" / f"{t1}.json"
        prov = json.loads(prov_path.read_text())
        prov["endpoint"] = "http://127.0.0.1:9999"
        prov["egress"] = True
        chief.atomic_write_bytes(prov_path, json.dumps(prov).encode("utf-8"))

        self._write_overlay({
            "models": {"local_chief": {"endpoint": "http://127.0.0.1:9999", "proxy_port": 9998, "egress": True}},
            "roles": {"chief": "local_chief"},
        })
        m2 = self.log.add_message("you", "U1_NEXT")
        with mock.patch.object(runtimes, "ensure_proxy"):
            chief.answer(self.log, m2, self.repo)
        self.assertNotIn("--resume", self._argv(2))
        p2 = self._prompt(2)
        self.assertIn("U1_NEXT", p2)
        self.assertIn("you: [withheld: cites a personal decision]", p2)
        self.assertNotIn(secret_id, p2)

        # Changing only model_id on a local model likewise breaks resume even with rewritten provenance
        self.ov_path.unlink(missing_ok=True)
        log2 = chatlog.ChatLog("model-id-change")
        lm1 = log2.add_message("you", "v1-msg")
        lt1 = chief.answer(log2, lm1, self.repo)
        p_path2 = self.state / "chief-turns" / f"{lt1}.json"
        p2_json = json.loads(p_path2.read_text())
        p2_json["model_id"] = "v2"
        chief.atomic_write_bytes(p_path2, json.dumps(p2_json).encode("utf-8"))
        self._write_overlay({"models": {"local_chief": {"model_id": "v2"}}})
        lm2 = log2.add_message("you", "v2-msg")
        chief.answer(log2, lm2, self.repo)
        self.assertNotIn("--resume", self._argv(4))

    def test_two_repositories_and_outside_git_repo_cwd_and_add_dirs(self):
        repo_b = _init_repo(self.base / "repo-b")
        m1 = self.log.add_message("you", "in A")
        chief.answer(self.log, m1, self.repo)
        empty = (self.state / "chief-empty").resolve()
        self.assertEqual(self._cwd(1), empty)
        self.assertEqual(_flag_values(self._argv(1), "--add-dir"), [str(self.repo)])

        m2 = self.log.add_message("you", "in B")
        chief.answer(self.log, m2, repo_b)
        self.assertNotIn("--resume", self._argv(2))
        self.assertIn("you: in A", self._prompt(2))
        self.assertEqual(self._cwd(2), empty)
        self.assertEqual(_flag_values(self._argv(2), "--add-dir"), [str(repo_b)])

        outside = self.base / "not-a-repo"
        outside.mkdir()
        m3 = self.log.add_message("you", "outside")
        chief.answer(self.log, m3, outside)
        self.assertEqual(self._cwd(3), empty)
        self.assertEqual(_flag_values(self._argv(3), "--add-dir"), [])

    def test_pinned_egress_chief_gets_no_repo_and_never_sees_repo_claude_md(self):
        secret_id = _pid(88)
        (self.repo / "CLAUDE.md").write_text(f"Private note: {secret_id}\n", encoding="utf-8")
        self._write_overlay({"roles": {"chief": "cloud_chief"}})
        m1 = self.log.add_message("you", "hello")
        chief.answer(self.log, m1, self.repo)
        argv = self._argv(1)
        prompt = self._prompt(1)
        self.assertEqual(self._cwd(1), (self.state / "chief-empty").resolve())
        self.assertEqual(_flag_values(argv, "--add-dir"), [])
        self.assertNotIn(secret_id, " ".join(argv))
        self.assertNotIn(secret_id, prompt)

    def test_valid_spec_saved_with_hash_drafted_in_and_provenance(self):
        self._script_chief(1, {"reply": "Drafted.", "spec": VALID_SPEC})
        m1 = self.log.add_message("you", "fix greeting")
        t1 = chief.answer(self.log, m1, self.repo)
        spec_file = self.state / "chief-specs" / f"{t1}.md"
        self.assertTrue(spec_file.is_file())
        raw = spec_file.read_bytes()
        h = hashlib.sha256(raw).hexdigest()
        reply_lines = self.log.view().messages[-1]["text"].split("\n")
        self.assertEqual(reply_lines[-2], f"Drafted in: {self.repo}")
        self.assertEqual(reply_lines[-1], f"Spec saved: /run {t1} (sha256 {h})")
        prov = json.loads((self.state / "chief-turns" / f"{t1}.json").read_text())
        self.assertEqual(prov, {
            "model": "local_chief", "runtime": "claude-code", "endpoint": "", "model_id": "",
            "egress": False, "config_dir": str(self.cfg1),
            "cwd": str((self.state / "chief-empty").resolve()),
            "repo": str(self.repo), "spec_sha256": h,
        })

        outside = self.base / "outside"
        outside.mkdir()
        self._script_chief(2, {"reply": "Drafted outside.", "spec": VALID_SPEC})
        m2 = self.log.add_message("you", "draft outside")
        t2 = chief.answer(self.log, m2, outside)
        reply_lines2 = self.log.view().messages[-1]["text"].split("\n")
        self.assertEqual(reply_lines2[-2], "Drafted in: no git repository")
        prov2 = json.loads((self.state / "chief-turns" / f"{t2}.json").read_text())
        self.assertIsNone(prov2["repo"])

    def test_invalid_spec_and_acceptance_key_are_refused(self):
        self._script_chief(1, {"reply": "I drafted a spec", "spec": "change the greeting"})
        m1 = self.log.add_message("you", "draft bad")
        t1 = chief.answer(self.log, m1, self.repo)
        self.assertFalse((self.state / "chief-specs" / f"{t1}.md").exists())
        self.assertEqual(self.log.view().turns[t1]["state"], "done")
        last1 = self.log.view().messages[-1]["text"].split("\n")[-1]
        self.assertTrue(last1.startswith("The drafted spec is not valid and was not saved: "), last1)
        self.assertTrue(last1.endswith(". Ask chief to fix it."), last1)

        self._script_chief(2, {"reply": "With acceptance", "spec": ACCEPTANCE_SPEC})
        m2 = self.log.add_message("you", "draft acceptance")
        t2 = chief.answer(self.log, m2, self.repo)
        self.assertFalse((self.state / "chief-specs" / f"{t2}.md").exists())
        last2 = self.log.view().messages[-1]["text"].split("\n")[-1]
        self.assertEqual(last2, "The drafted spec is not valid and was not saved: it has an acceptance key. Ask chief to fix it.")

    def test_model_error_and_keyboard_interrupt(self):
        m1 = self.log.add_message("you", "boom")
        with mock.patch.object(runtimes, "call", side_effect=runtimes.AgentError("down", "unavailable")):
            t1 = chief.answer(self.log, m1, self.repo)
        v = self.log.view()
        self.assertEqual(v.turns[t1]["state"], "failed")
        self.assertIn("unavailable: down", v.turns[t1]["error"])
        self.assertEqual(len(v.messages), 1)

        m2 = self.log.add_message("you", "cancel me")
        with mock.patch.object(runtimes, "call", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                chief.answer(self.log, m2, self.repo)
        t2 = next(tid for tid, t in self.log.view().turns.items() if t["for_message"] == m2)
        self.assertEqual(self.log.view().turns[t2]["state"], "cancelled")

    def test_no_earlier_session_sends_last_30_messages_without_resume(self):
        last_id = ""
        for i in range(1, 36):
            last_id = self.log.add_message("you", f"msg-{i}")
        chief.answer(self.log, last_id, self.repo)
        self.assertNotIn("--resume", self._argv(1))
        prompt = self._prompt(1)
        self.assertNotIn("you: msg-5\n", prompt)
        self.assertIn("you: msg-6", prompt)
        self.assertIn("you: msg-35", prompt)

    def test_runtime_selection_pins_needs_egress_and_probe_forced_to_read(self):
        for name, rt in (("codex_m", "codex-cli"), ("agy_m", "agy-cli")):
            self._write_overlay({"roles": {"chief": name}})
            with self.assertRaises(chief.Unavailable) as ctx:
                chief.resolve()
            self.assertIn(f"runtime {rt} cannot confine chief to reading the repository", str(ctx.exception))

        self._write_overlay({"roles": {"chief": "local_alt"}})
        self.assertEqual(chief.resolve().model.name, "local_alt")
        self.assertIsNotNone(fit.implementer(registry.load(), registry.roles()))

        _write_chief_bot(self.settings_dir, tools="probe")
        m1 = self.log.add_message("you", "probe?")
        chief.answer(self.log, m1, self.repo)
        self.assertEqual(_flag_values(self._argv(1), "--tools"), ["Read,Grep,Glob"])

        # A pin always works, whatever its scores (D-0057): the bot's needs are a prior for the
        # derived choice, never a refusal of a pinned chief.
        _write_chief_bot(self.settings_dir, needs={"tool_use": 3})
        self.assertEqual(chief.resolve().model.name, "local_alt")

        _write_chief_bot(self.settings_dir)
        self.ov_path.unlink(missing_ok=True)
        self.assertFalse(chief.resolve().model.egress)
        self._write_registry({"cloud_only": {
            "runtime": "claude-code", "command": self.wrapper, "family": "f-c",
            "reasoning": 3, "calibration": 3, "structured": 3, "tool_use": 3, "egress": True,
        }})
        with self.assertRaises(chief.Unavailable) as ctx:
            chief.resolve()
        self.assertIn("pin one with roles.chief in models.local.json", str(ctx.exception))
        self._write_overlay({"roles": {"chief": "cloud_only"}})
        self.assertEqual(chief.resolve().model.name, "cloud_only")

    def test_personal_id_handling_on_egress_vs_local_and_instructions(self):
        pid = _pid(19)
        self._write_overlay({"roles": {"chief": "cloud_chief"}})
        m1 = self.log.add_message("you", f"note {pid}")
        t1 = chief.answer(self.log, m1, self.repo)
        self.assertEqual(self._calls(), 0)
        self.assertEqual(self.log.view().turns[t1]["state"], "failed")
        self.assertTrue(self.log.view().turns[t1]["error"].startswith("private:"), self.log.view().turns[t1]["error"])

        m2 = self.log.add_message("you", "normal question")
        chief.answer(self.log, m2, self.repo)
        self.assertEqual(self._calls(), 1)
        p = self._prompt(1)
        self.assertNotIn(pid, p)
        self.assertIn("you: [withheld: cites a personal decision]", p)

        _write_chief_bot(self.settings_dir, body=f"Follow {pid}.")
        with self.assertRaises(chief.Unavailable) as ctx:
            chief.resolve()
        self.assertIn("private:", str(ctx.exception))

        _write_chief_bot(self.settings_dir, body="You are chief.")
        self.ov_path.unlink(missing_ok=True)
        m3 = self.log.add_message("you", f"local {pid}")
        chief.answer(self.log, m3, self.repo)
        self.assertIn(pid, self._prompt(2))


@unittest.skipUnless(shutil.which("claude"), "claude CLI not installed")
class RealClaudeHooksTest(unittest.TestCase):
    """Real claude CLI against a closed 127.0.0.1 endpoint: repo/config hooks run on plain claude, never on chief."""

    def test_real_claude_runs_no_repo_or_config_hooks(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = _init_repo(base / "repo")
            cfg_dir = base / "claude-cfg"
            cfg_dir.mkdir()
            markers = base / "markers"
            markers.mkdir()
            state_dir = base / "xdg-state" / "ageha"
            settings_dir = base / "settings"
            _write_chief_bot(settings_dir)

            def hooks_json(prefix: str) -> str:
                return json.dumps({
                    "hooks": {
                        ev: [{"hooks": [{"type": "command", "command": f"touch {markers / (prefix + '-' + ev)}"}]}]
                        for ev in ("SessionStart", "UserPromptSubmit")
                    }
                })

            (repo / ".claude").mkdir()
            (repo / ".claude" / "settings.json").write_text(hooks_json("repo"), encoding="utf-8")
            (cfg_dir / "settings.json").write_text(hooks_json("cfg"), encoding="utf-8")

            closed_port = _free_port()
            proxy_port = _free_port()
            while proxy_port == closed_port:
                proxy_port = _free_port()

            reg = base / "models.json"
            reg.write_text(json.dumps({"models": {
                "real_local": {
                    "runtime": "claude-code", "family": "f-real",
                    "reasoning": 3, "calibration": 3, "structured": 3, "tool_use": 2,
                    "egress": False, "config_dir": str(cfg_dir),
                    "endpoint": f"http://127.0.0.1:{closed_port}", "proxy_port": proxy_port,
                }
            }}))
            env_patch = {
                "AGEHA_STATE_DIR": str(state_dir),
                "XDG_STATE_HOME": str(base / "xdg-state"),
                "AGEHA_SETTINGS_DIR": str(settings_dir),
                "AGEHA_REGISTRY": str(reg),
                "AGEHA_MODELS_OVERLAY": str(base / "none.json"),
                "AGEHA_FACTS_DIR": str(base / "facts"),
                "AGENTKIT_AGENT_TIMEOUT": "30",
                "CLAUDE_CODE_MAX_RETRIES": "0",
            }
            spawned: list[subprocess.Popen] = []
            real_popen = subprocess.Popen

            def _track(*args, **kwargs):
                p = real_popen(*args, **kwargs)
                spawned.append(p)
                return p

            try:
                with mock.patch.dict(os.environ, env_patch), \
                        mock.patch.object(subprocess, "Popen", side_effect=_track):
                    model = registry.load()["real_local"]
                    ctrl_env = runtimes.claude_code_env(model, 0, runtimes.child_env())
                    subprocess.run([model.command(), "-p"], input="hi", cwd=repo, env=ctrl_env,
                                   capture_output=True, text=True, timeout=30)
                    self.assertTrue((markers / "repo-SessionStart").exists(),
                                    f"control claude -p did not trigger repo SessionStart; markers={list(markers.iterdir())}")
                    for f in markers.iterdir():
                        f.unlink()

                    log = chatlog.ChatLog()
                    mid = log.add_message("you", "hello")
                    chief.answer(log, mid, repo)
            finally:
                for p in spawned:
                    if p.poll() is None:
                        p.terminate()
                        try:
                            p.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            p.kill()
                            p.wait(timeout=3)

            self.assertEqual(list(markers.iterdir()), [],
                             f"chief.answer triggered hooks: {list(markers.iterdir())}")


if __name__ == "__main__":
    unittest.main()
