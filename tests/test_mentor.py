"""An implementer stuck past the mentor time gets advice from another model and continues with it (team/S9)."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentkit import admission, agents, events, fit, store, task, tunables  # noqa: E402
from agentkit.registry import Model  # noqa: E402
from agentkit.runtimes import AgentError, Reply  # noqa: E402
from agentkit.spec import parse  # noqa: E402

SPEC = "---\ntitle: Add div\nallowed_paths:\n  - calc.py\n---\n\nAdd div(a, b).\n"
PLANTED = {"type": "assistant", "message": {"content": [
    {"type": "thinking", "thinking": "SECRET-THOUGHT"},
    {"type": "text", "text": "SECRET-WORDS"},
    {"type": "tool_use", "name": "Edit", "input": {"file_path": "/planted/path.py", "command": "planted-cmd --x"}}]}}


def model(name, family, runtime="claude-code", egress=False):
    return Model(name=name, runtime=runtime, family=family, egress=egress)


class MentorFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.wt, self.state_dir, facts = base / "wt", base / "state", base / "facts"
        self.wt.mkdir()
        env = {k: v for k, v in os.environ.items() if k not in ("AGENTKIT_AGENT_TIMEOUT",)}
        env.update({"AGEHA_FACTS_DIR": str(facts), "AGEHA_REX": "0", "GIT_CONFIG_GLOBAL": "/dev/null",
                    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                    "GIT_COMMITTER_EMAIL": "t@t", "AGENTTRACE_ENV_FILE": "/dev/null"})
        for p in (mock.patch.dict(os.environ, env, clear=True), mock.patch.object(store, "ROOT", self.state_dir),
                  mock.patch.object(task, "_say", lambda *a, **k: None),
                  mock.patch.object(task.rexui, "status", lambda *a, **k: None),
                  mock.patch.object(task.rexui, "agent_host", lambda t: None)):
            p.start()
            self.addCleanup(p.stop)
        self.git("init", "-q", "-b", "main")
        (self.wt / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "init")
        self.impl = model("impl", "fam-a")
        self.other = model("other", "fam-c")
        self.mentor_model = model("mentor", "fam-b")
        self.reviewer = self.other
        self.calls, self.mentor_calls = [], []
        self.behaviour = []  # per implement call: "timeout", "admission" or "ok"
        self.mentor_reply = "ADVICE-1: stop looping in calc.py div"

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.wt), *args], check=True, capture_output=True,
                              text=True).stdout.strip()

    def round_state(self, architect="default", prompt_extra="", prompt=None):
        architect = self.mentor_model if architect == "default" else architect
        t = store.Task(id="mentor-task", repo=str(self.wt), base="main", base_sha=self.git("rev-parse", "HEAD"),
                       mode="local", title="Add div", worktree=str(self.wt), contract={"advice": []})
        t.dir.mkdir(parents=True)
        cast = fit.Team(implementer=self.impl, contract=self.other, reviewer=self.reviewer, architect=architect)
        base_prompt = "BASE PROMPT\n" + SPEC
        return task.RoundState(t=t, spec=parse(SPEC), repo=self.wt, scratch=t.dir / "scratch", models={}, cast=cast,
                               resume_from=None, budget=None, brief=None, context="", conflicts=[], wt=self.wt,
                               decision_ids=(), base_prompt=base_prompt,
                               prompt=prompt if prompt is not None else base_prompt + prompt_extra, n=0)

    def fake_implement(self, m, worktree, prompt, log_path, resume=None, pane=None, timeout_s=None):
        n = len(self.calls)
        self.calls.append({"model": m, "prompt": prompt, "resume": resume, "timeout_s": timeout_s, "log": log_path})
        kind = self.behaviour[n] if n < len(self.behaviour) else "ok"
        if kind == "admission":
            try:
                raise admission.Timeout("no slot")
            except admission.Timeout as e:
                raise AgentError("waited for a slot", "timeout") from e
        if kind == "noop":  # finishes without touching the repository
            return Reply(session_id="s1", text="done", structured=None, log="")
        if kind in ("revert", "revert-then-edit"):  # backs out all the work so far
            for f in Path(worktree).glob("work*.py"):
                f.unlink()
            if kind == "revert-then-edit":
                (Path(worktree) / "div.py").write_text("def div(a, b):\n    return a / b\n")
            return Reply(session_id="s1", text="done", structured=None, log="")
        if kind == "restore-ignored":  # puts back the tracked, gitignored file the first call deleted
            (Path(worktree) / "keep.log").write_text("kept\n")
            return Reply(session_id="s1", text="done", structured=None, log="")
        (Path(worktree) / f"work{n}.py").write_text(f"x = {n}\n")
        if kind == "timeout-delete-ignored":
            (Path(worktree) / "keep.log").unlink()
        if kind == "timeout-unmerged":  # a three-way patch left conflict stages in the index
            (Path(worktree) / "conflict.py").write_text("<<<<<<< ours\nx = 1\n=======\nx = 2\n>>>>>>> theirs\n")
            blob = self.git("hash-object", "-w", "conflict.py")
            subprocess.run(["git", "-C", str(worktree), "update-index", "--index-info"], check=True,
                           input="".join(f"100644 {blob} {stage}\tconflict.py\n" for stage in (1, 2, 3)), text=True)
        if kind == "timeout-latin1":
            (Path(worktree) / "latin1.py").write_bytes(b"# caf\xe9\nx = 1\n")  # valid Latin-1, not UTF-8
        if kind.startswith("timeout"):
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.with_suffix(".stream").write_text(
                "#who\timpl\n" + f"1.0\t1\t{json.dumps(PLANTED)}\n" + "2.0\t2\t{\"partial\": ")
            try:
                raise subprocess.TimeoutExpired(["cli"], timeout_s or 0)
            except subprocess.TimeoutExpired as e:
                raise AgentError("cli timed out", "timeout") from e
        return Reply(session_id="s1", text="done", structured=None, log="")

    def fake_mentor(self, m, cwd, spec_text, progress, diff, log_path):
        self.mentor_calls.append({"model": m, "cwd": Path(cwd), "cwd_existed": Path(cwd).is_dir(),
                                  "cwd_files": list(Path(cwd).iterdir()), "spec": spec_text,
                                  "progress": progress, "diff": diff, "log": log_path})
        if isinstance(self.mentor_reply, Exception):
            raise self.mentor_reply
        return self.mentor_reply

    def run_round(self, state):
        with mock.patch.object(agents, "implement", self.fake_implement), \
                mock.patch.object(agents, "mentor", self.fake_mentor):
            return task._round_implement(state)

    def types(self):
        return [e.type for e in events.for_task("mentor-task") if e.type in ("mentored", "mentor_failed", "implemented")]


class MentorPathTest(MentorFixture):
    def test_g1_a_timed_out_implementer_continues_with_the_advice(self):
        self.behaviour = ["timeout", "ok"]
        state = self.round_state()
        self.assertIsNone(self.run_round(state))
        self.assertEqual(len(self.calls), 2)
        first, second = self.calls
        self.assertEqual(first["timeout_s"], tunables.value("mentor_after_s"))
        self.assertIsNone(second["timeout_s"])  # the full configured timeout
        self.assertIsNone(second["resume"])
        self.assertIn("ADVICE-1: stop looping", second["prompt"])
        self.assertIn("Advice from a mentor who read your log and diff", second["prompt"])
        self.assertTrue(second["prompt"].startswith(state.base_prompt + "\n\nThe work so far is in the repository"))
        self.assertEqual(self.types(), ["mentored", "implemented"])
        ev = [e for e in events.for_task("mentor-task") if e.type == "mentored"][0].payload
        self.assertEqual((ev["round"], ev["mentor"], ev["mentor_after_s"]), (1, "mentor", 900))
        self.assertIn("elapsed_s", ev)
        m = self.mentor_calls[0]
        self.assertEqual(m["log"].name, "mentor-1.txt")
        self.assertIn("work0.py", m["diff"])  # the timed-out call's work was committed first
        self.assertIn("Add div(a, b).", m["spec"])

    def test_g2_no_architect_or_the_same_model_means_one_call_as_today(self):
        for architect in (None, model("impl", "fam-a")):
            with self.subTest(architect=architect):
                self.calls.clear()
                self.behaviour = ["ok"]
                state = self.round_state(architect=architect)
                self.run_round(state)
                self.assertEqual(len(self.calls), 1)
                self.assertIsNone(self.calls[0]["timeout_s"])
                self.assertEqual(self.mentor_calls, [])
                self.assertNotIn("mentored", self.types())
                shutil.rmtree(state.t.dir)

    def test_g3_a_failed_mentor_still_makes_the_second_call_without_advice(self):
        self.behaviour = ["timeout", "ok"]
        self.mentor_reply = AgentError("mentor timed out", "timeout")
        self.run_round(self.round_state())
        self.assertEqual(len(self.calls), 2)
        self.assertNotIn("Advice from a mentor", self.calls[1]["prompt"])
        self.assertIsNone(self.calls[1]["resume"])
        self.assertEqual(self.types(), ["mentored", "mentor_failed", "implemented"])

    def test_g4_a_second_timeout_is_handled_as_today(self):
        self.behaviour = ["timeout", "timeout"]
        with self.assertRaises(AgentError) as cm:
            self.run_round(self.round_state())
        self.assertEqual(cm.exception.kind, "timeout")
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(len(self.mentor_calls), 1)
        self.assertEqual(self.types(), ["mentored"])

    def test_g6_an_admission_wait_gets_no_mentor(self):
        self.behaviour = ["admission", "ok"]
        self.run_round(self.round_state())
        self.assertEqual(len(self.calls), 2)
        self.assertIsNone(self.calls[1]["timeout_s"])
        self.assertEqual(self.calls[1]["prompt"], self.calls[0]["prompt"])
        self.assertEqual(self.mentor_calls, [])
        self.assertEqual(self.types(), ["implemented"])

    def test_g6_an_architect_outside_read_only_runtimes_is_no_mentor(self):
        self.behaviour = ["ok"]
        self.run_round(self.round_state(architect=model("mentor", "fam-b", runtime="not-read-only")))
        self.assertEqual(len(self.calls), 1)
        self.assertIsNone(self.calls[0]["timeout_s"])
        self.assertNotIn("mentored", self.types())

    def test_g6_an_agent_timeout_at_or_below_the_mentor_time_keeps_todays_path(self):
        self.behaviour = ["timeout"]
        with mock.patch.dict(os.environ, {"AGENTKIT_AGENT_TIMEOUT": "900"}), self.assertRaises(AgentError):
            self.run_round(self.round_state())
        self.assertEqual(len(self.calls), 1)
        self.assertIsNone(self.calls[0]["timeout_s"])
        self.assertEqual(self.mentor_calls, [])
        self.assertNotIn("mentored", self.types())

    def test_g6_repair_instructions_reach_the_second_call(self):
        self.behaviour = ["timeout", "ok"]
        self.run_round(self.round_state(prompt_extra="\n\nFIX THE BLOCKING FINDING: div(1, 0)"))
        self.assertIn("FIX THE BLOCKING FINDING: div(1, 0)", self.calls[1]["prompt"])
        self.assertEqual(self.calls[1]["prompt"].count("BASE PROMPT"), 1)

    def test_work_backed_out_after_the_mentor_is_a_round_without_changes(self):
        self.behaviour = ["timeout", "revert"]
        state = self.round_state()
        self.assertIsNone(self.run_round(state).result)
        self.assertEqual(state.rnd["outcome"], "no changes")
        self.assertIn("You made no changes", state.prompt)
        self.assertIn("decided", [e.type for e in events.for_task("mentor-task")])

    def test_a_no_op_retry_after_the_backed_out_mentored_round_stops_as_no_progress(self):
        self.behaviour = ["timeout", "revert", "noop"]
        state = self.round_state()
        self.assertIsNone(self.run_round(state).result)  # round 1: mentored, then backed out
        end = self.run_round(state)  # round 2: not mentored, no edits
        self.assertEqual(state.rnd["outcome"], "no changes")
        self.assertEqual(end.result["stop_reason"], "no_progress")
        self.assertEqual(len(self.mentor_calls), 1)

    def test_the_checkpoint_folds_into_the_rounds_one_commit_and_a_reverted_edit_does_not_block_a_rebase(self):
        self.behaviour = ["timeout", "revert-then-edit"]
        state = self.round_state()
        self.assertIsNone(self.run_round(state))
        self.assertIn("work0.py", self.mentor_calls[0]["diff"])  # the mentor still saw the checkpointed work
        base = state.t.base_sha
        self.assertEqual(self.git("rev-list", "--count", f"{base}..HEAD"), "1")
        self.assertEqual(self.git("diff", "--name-only", base, "HEAD"), "div.py")
        # the base moves on with a work0.py of its own: the edit made before the mentor and reverted after it
        # must not conflict when the merge gate rebases (task._prepare)
        self.git("checkout", "-q", "-b", "up", base)
        (self.wt / "work0.py").write_text("y = 'upstream'\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "upstream")
        self.git("checkout", "-q", "main")
        self.git("rebase", "-q", "up")
        self.assertEqual((self.wt / "work0.py").read_text(), "y = 'upstream'\n")

    def test_a_second_timeout_with_an_unmerged_index_still_raises_the_timeout_and_keeps_the_work(self):
        self.behaviour = ["timeout", "timeout-unmerged"]
        state = self.round_state()
        with self.assertRaises(AgentError) as cm:
            self.run_round(state)
        self.assertEqual(cm.exception.kind, "timeout")
        base = state.t.base_sha
        self.assertEqual(self.git("rev-list", "--count", f"{base}..HEAD"), "1")
        self.assertEqual(self.git("diff", "--name-only", base, "HEAD").split(), ["conflict.py", "work0.py", "work1.py"])

    def test_a_non_utf8_edit_still_reaches_the_mentor_and_the_second_call(self):
        self.behaviour = ["timeout-latin1", "ok"]
        self.run_round(self.round_state())
        self.assertEqual(len(self.mentor_calls), 1)
        self.assertIn("latin1.py", self.mentor_calls[0]["diff"])
        self.assertEqual(len(self.calls), 2)
        self.assertIn("ADVICE-1", self.calls[1]["prompt"])

    def test_g6_a_resumed_rounds_own_prompt_is_kept_with_the_base(self):
        self.behaviour = ["timeout", "ok"]
        self.run_round(self.round_state(prompt="VERIFY TAIL: test_div failed"))
        p = self.calls[1]["prompt"]
        self.assertTrue(p.startswith("BASE PROMPT"))
        self.assertIn("VERIFY TAIL: test_div failed", p)

    def test_a_tracked_ignored_file_deleted_before_the_mentor_and_restored_after_it_stays(self):
        (self.wt / ".gitignore").write_text("*.log\n")
        (self.wt / "keep.log").write_text("kept\n")
        self.git("add", "-f", ".gitignore", "keep.log")
        self.git("commit", "-qm", "tracked ignored file")
        self.behaviour = ["timeout-delete-ignored", "restore-ignored"]
        self.assertIsNone(self.run_round(self.round_state()))
        self.assertEqual(self.types(), ["mentored", "implemented"])
        self.assertIn("keep.log", self.git("ls-files"))
        self.assertEqual(self.git("show", "HEAD:keep.log"), "kept")
        self.assertEqual(self.git("rev-list", "--count", "HEAD"), "3")  # the checkpoint folded into one commit

    def test_the_packed_source_is_not_sent_again_to_the_advised_call(self):
        self.behaviour = ["timeout", "ok"]
        self.run_round(self.round_state(prompt_extra=task._CODE_HEADER + "PACKED-SOURCE"))
        self.assertIn("PACKED-SOURCE", self.calls[0]["prompt"])
        self.assertNotIn("PACKED-SOURCE", self.calls[1]["prompt"])
        self.assertIn("ADVICE-1", self.calls[1]["prompt"])


class MentorPrivacyTest(MentorFixture):
    def test_g7_a_local_mentor_and_implementer_get_the_tool_calls_without_the_models_words(self):
        self.behaviour = ["timeout", "ok"]
        self.run_round(self.round_state())
        progress = self.mentor_calls[0]["progress"]
        self.assertIn("/planted/path.py", progress)
        self.assertIn("planted-cmd --x", progress)
        for word in ("SECRET-THOUGHT", "SECRET-WORDS", "partial"):
            self.assertNotIn(word, progress)

    def test_g7_a_hosted_mentor_gets_the_withheld_text_and_the_stream_is_not_opened(self):
        self.mentor_model = self.reviewer = model("mentor", "fam-b", egress=True)  # the primary reviewer
        self.behaviour = ["timeout", "ok"]
        with mock.patch.object(task, "_mentor_progress") as read:
            self.run_round(self.round_state())
        read.assert_not_called()
        progress = self.mentor_calls[0]["progress"]
        self.assertEqual(progress, task.MENTOR_WITHHELD)
        self.assertNotIn("/planted/path.py", progress)
        self.assertNotIn("planted-cmd", progress)

    def test_g8_a_hosted_implementer_withholds_the_stream_from_a_local_mentor(self):
        self.impl = model("impl", "fam-a", egress=True)
        self.behaviour = ["timeout", "ok"]
        with mock.patch.object(task, "_mentor_progress") as read:
            self.run_round(self.round_state())
        read.assert_not_called()
        self.assertEqual(self.mentor_calls[0]["progress"], task.MENTOR_WITHHELD)

    def test_g8_the_mentor_works_in_an_empty_directory_outside_the_worktree(self):
        for egress in (True, False):
            with self.subTest(egress=egress):
                self.mentor_model = model("mentor", "fam-b", egress=egress)
                self.reviewer = self.mentor_model if egress else self.other  # a hosted mentor is the primary reviewer
                self.calls.clear()
                self.mentor_calls.clear()
                self.behaviour = ["timeout", "ok"]
                state = self.round_state()
                self.run_round(state)
                m = self.mentor_calls[0]
                self.assertNotEqual(m["cwd"].resolve(), self.wt.resolve())
                self.assertFalse(m["cwd"].resolve().is_relative_to(self.wt.resolve()))
                self.assertTrue(m["cwd_existed"])
                self.assertEqual(m["cwd_files"], [])
                self.assertFalse(m["cwd"].exists())  # removed after the call
                shutil.rmtree(state.t.dir)
                self.git("reset", "-q", "--hard", state.t.base_sha)

    def test_g9_a_hosted_architect_that_is_not_the_primary_reviewer_is_no_mentor(self):
        self.mentor_model = model("mentor", "fam-b", egress=True)
        self.behaviour = ["ok"]
        self.run_round(self.round_state())
        self.assertEqual(len(self.calls), 1)
        self.assertIsNone(self.calls[0]["timeout_s"])
        self.assertEqual(self.mentor_calls, [])
        self.assertNotIn("mentored", self.types())

    def test_g10_the_progress_holds_only_the_tool_uses_name_and_input(self):
        stream = Path(self.tmp.name) / "implement-1.stream"
        result = {"type": "result", "subtype": "error_max_turns", "is_error": True}
        stream.write_text("#who\timpl\n" + f"1.0\t1\t{json.dumps(PLANTED)}\n" + f"2.0\t2\t{json.dumps(result)}\n"
                          + "3.0\t3\t{\"item\": {\"type\": \"command\", \"command\": \"codex-cmd\"}}\n")
        progress = task._mentor_progress(stream)
        self.assertEqual(progress, json.dumps({"name": "Edit", "input": PLANTED["message"]["content"][2]["input"]}))
        for word in ("SECRET-THOUGHT", "SECRET-WORDS", "error_max_turns", "codex-cmd", "assistant", "tool_use"):
            self.assertNotIn(word, progress)

    def test_progress_without_a_stream_file_or_tool_use_says_so(self):
        self.assertEqual(task._mentor_progress(Path(self.tmp.name) / "missing.stream"), task.MENTOR_NO_RECORD)
        only_text = Path(self.tmp.name) / "text.stream"
        only_text.write_text("#who\timpl\n1.0\t1\t" + json.dumps(
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "hi"}]}}) + "\n")
        self.assertEqual(task._mentor_progress(only_text), task.MENTOR_NO_RECORD)


class MentorAgentTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": self.tmp.name})
        p.start()
        self.addCleanup(p.stop)
        os.environ.pop("AGENTKIT_AGENT_TIMEOUT", None)
        self.m = model("mentor", "fam-b")

    def test_g8_the_mentor_call_is_read_only_and_bounded_by_mentor_timeout_s(self):
        seen = []

        def fake_call(m, req):
            seen.append(req)
            return Reply(session_id=None, text="", structured={"advice": "do X"}, log="")

        with mock.patch.object(agents, "call", fake_call):
            out = agents.mentor(self.m, Path(self.tmp.name), "SPEC", "PROGRESS", "DIFF", Path(self.tmp.name) / "l.txt")
        self.assertEqual(out, "do X")
        req = seen[0]
        self.assertEqual(req.access, "read")
        self.assertEqual(req.schema, agents.MENTOR_SCHEMA)
        self.assertEqual(req.system, agents.ENGLISH_REPLIES)
        self.assertEqual(req.add_dirs, ())
        self.assertLessEqual(req.timeout_s, tunables.value("mentor_timeout_s"))
        self.assertEqual(req.timeout_s, 150)
        for part in ("SPEC", "PROGRESS", "DIFF"):
            self.assertIn(part, req.prompt)

    def test_a_reply_without_string_advice_is_an_agent_error(self):
        for structured in (None, {}, {"advice": 3}):
            with self.subTest(structured=structured), mock.patch.object(
                    agents, "call", lambda m, req, s=structured: Reply(None, "", s, "")), \
                    self.assertRaises(AgentError):
                agents.mentor(self.m, Path(self.tmp.name), "S", "P", "D", Path(self.tmp.name) / "l.txt")

    def test_implement_takes_a_shorter_timeout_when_given(self):
        seen = []
        with mock.patch.object(agents, "call", lambda m, req: seen.append(req) or Reply(None, "", None, "")):
            agents.implement(self.m, Path(self.tmp.name), "P", Path(self.tmp.name) / "l.txt", timeout_s=42)
            agents.implement(self.m, Path(self.tmp.name), "P", Path(self.tmp.name) / "l.txt")
        self.assertEqual(seen[0].timeout_s, 42)
        self.assertEqual(seen[1].timeout_s, fit.settings(self.m, "implement").timeout_s)


if __name__ == "__main__":
    unittest.main()
