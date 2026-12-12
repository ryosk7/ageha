"""Integration tests for the agent-task loop with fake agents and real git repositories."""

import io
import json
import time
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from agentkit import decide  # noqa: E402
from agentkit.agents import (CONTRACT_PROMPT, CONSULT_KINDS, GUARANTEE_PARAGRAPH,  # noqa: E402
                             normalize_contract, parse_consult)
AGENT_TASK = HERE.parent / "bin" / "agent-task"
SPEC = "---\ntitle: Add div\nallowed_paths:\n  - calc.py\n  - test_calc.py\n---\n\nAdd div(a, b).\n"
FAIL_REVIEW = {"verdict": "request_changes", "findings": [
    {"severity": "blocking", "category": "missing-edge-case", "summary": "b=0 unhandled", "evidence": "div(1,0)",
     "reproduction": "python3 -c 'import calc; calc.div(1, 0)' -> ZeroDivisionError"}]}


def fail_review(n_blocking: int) -> dict:
    return {"verdict": "request_changes", "findings": [{**FAIL_REVIEW["findings"][0], "summary": f"problem {i}"}
                                                       for i in range(n_blocking)]}


# one blocking spec finding with a reproduction that names no declared guarantee
NO_GUARANTEE_REVIEW = {"verdict": "request_changes", "findings": [
    {**FAIL_REVIEW["findings"][0], "basis": "spec", "guarantee": ""}]}


# synthetic secrets, built at run time so no line of this file looks like one (tests/test_policy_secrets.py)
AWS_KEY = "AKIA" + "Q" * 16
LITERAL = "Xy7" + "-q" * 10  # an assigned-secret literal that matches no other shape
PASSWORD_LINE = f"printf 'PASSWORD = \"%s\"\\n' '{LITERAL}'"  # shell: prints the assignment line
PRINT_LITERAL = "sed -n 's/^PASSWORD = \"\\(.*\\)\"/\\1/p'"  # shell: prints the literal alone
LITERAL_B = "Pq9" + "_z" * 10  # a second literal: distinct, neither contains the other, no other shape
NAME_LITERAL = "Zq" + "7" * 4 + "_" + "mK" * 8  # a literal Git never quotes in a file name


def task_events(state: Path, task_id: str, kind: str) -> list[str]:
    con = sqlite3.connect(state / "events.db")
    return [p for (p,) in con.execute("SELECT payload FROM events WHERE task_id = ? AND type = ? ORDER BY seq",
                                      (task_id, kind))]


class RepoFixture(unittest.TestCase):
    """A git repo with a `make verify`, fake agents on AGENTKIT_*, and isolated state."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.repo, self.fake, self.state = base / "repo", base / "fake", base / "state"
        for p in (self.repo, self.fake):
            p.mkdir()
        wrapper = base / "bin"
        wrapper.mkdir()
        for role in ("implement", "claude"):
            w = wrapper / role
            w.write_text(f"#!/bin/sh\nFAKE_ROLE={role} exec {sys.executable} {HERE / 'fake_agent.py'} \"$@\"\n")
            w.chmod(0o755)
        for vendor in ("codex", "agy"):
            w = wrapper / vendor
            w.write_text(f"#!/bin/sh\nFAKE_VENDOR={vendor} exec {sys.executable} {HERE / 'fake_vendor.py'} \"$@\"\n")
            w.chmod(0o755)
        self.env = {**{k: v for k, v in os.environ.items()
                       if k not in ("CLAUDECODE", "TRACEPARENT", "AGENTKIT_EXTRA_REVIEW_WHEN", "AGEHA_REPORT",
                                    "AGEHA_IN_TAB", "AGEHA_CALLER_PID")  # never touch the user's reports or tabs
                       and not k.startswith("LANGFUSE_")},
                    "AGENTKIT_IMPLEMENTER": str(wrapper / "implement"), "AGENTKIT_CLAUDE": str(wrapper / "claude"),
                    "AGENTKIT_STATE_DIR": str(self.state), "FAKE_DIR": str(self.fake),
                    "AGENTKIT_CODEX": str(wrapper / "codex"), "AGENTKIT_AGY": str(wrapper / "agy"),
                    "AGENTKIT_REVIEWERS": "",  # never reach the real vendors from tests
                    "AGEHA_REGISTRY": str(HERE / "models.test.json"),  # test profiles, fake commands
                    "AGEHA_MODELS_OVERLAY": str(base / "models.local.json"),  # does not exist
                    "AGENTKIT_CONFIG": str(base / "agentkit.json"),  # does not exist: tests never read the real config
                    "AGENTTRACE_ENV_FILE": "/dev/null",  # never send test runs to the real Langfuse
                    "AGEHA_REX": "0",  # never open tabs in the user's Rex session
                    "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        self.git("init", "-q", "-b", "main")
        (self.repo / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        (self.repo / "Makefile").write_text("verify:\n\t@test ! -e BROKEN\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "init")
        (base / "spec.md").write_text(SPEC)
        self.spec = base / "spec.md"

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args, cwd=None):
        return subprocess.run(["git", "-C", str(cwd or self.repo), *args], check=True, capture_output=True,
                              text=True, env=self.env).stdout.strip()

    def script(self, name, body):
        (self.fake / name).write_text(body)

    def run_task(self, *extra):
        p = subprocess.run([str(AGENT_TASK), "run", "-C", str(self.repo), "--mode", "local", *extra, str(self.spec)],
                           capture_output=True, text=True, env=self.env)
        report = json.loads(p.stdout[p.stdout.index("{\n"):])
        return p.returncode, report

    def calls(self, kind):
        f = self.fake / f"count-{kind}"
        return int(f.read_text()) if f.exists() else 0

    def task_state(self, r):
        return json.loads(Path(r["state"]).read_text())


class TaskLoopTest(RepoFixture):

    def test_happy_path_squash_merges_into_checked_out_main(self):
        self.script("implement-1.sh", "printf 'def div(a, b):\\n    return a // b\\n' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (0, "merged"), r)
        self.assertIn("def div", (self.repo / "calc.py").read_text())
        msg = self.git("log", "-1", "--format=%B")
        self.assertIn("Agent-Task: ", msg)
        self.assertEqual(self.git("rev-list", "--count", "HEAD"), "2")  # one squashed commit
        self.assertEqual(self.git("worktree", "list").count("\n"), 0)  # worktree removed
        self.assertEqual(self.git("branch", "--list", "agent/*"), "")

    def test_spec_reaches_agents_on_stdin(self):
        # regression: a spec starts with '---'; passed in argv the real CLI took it for an option
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual(r["status"], "merged", r)
        self.assertTrue((self.fake / "prompt-implement-1.txt").read_text().startswith("---\ntitle: Add div"))
        self.assertIn("title: Add div", (self.fake / "prompt-contract-1.txt").read_text())

    def test_agent_crash_is_error_and_discard_cleans_up(self):
        self.script("implement-1.sh", "exit 7\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (1, "error"))
        p = subprocess.run([str(AGENT_TASK), "discard", r["task"]], capture_output=True, text=True, env=self.env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.git("branch", "--list", "agent/*"), "")

    def test_implementer_gets_explicit_permissions_not_auto_mode(self):
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        self.run_task()
        argv = json.loads((self.fake / "argv-implement-1.json").read_text())
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "acceptEdits")
        allowed = argv[argv.index("--allowedTools") + 1]
        self.assertIn("Bash(make *)", allowed)
        self.assertIn("--strict-mcp-config", argv)  # no MCP tool definitions in the implementer's context
        self.assertEqual(argv[argv.index("--tools") + 1], "Read,Edit,Write,Glob,Grep,Bash,Skill")
        for kind in ("contract", "review"):
            self.assertIn("--strict-mcp-config", json.loads((self.fake / f"argv-{kind}-1.json").read_text()))
        self.assertNotIn("Bash(rm", allowed)

    def test_the_implementer_runs_confined_and_never_unconfined(self):
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        self.run_task()
        argv = json.loads((self.fake / "argv-implement-1.json").read_text())
        settings = json.loads(argv[argv.index("--settings") + 1])
        box = settings["sandbox"]
        self.assertEqual((box["enabled"], box["failIfUnavailable"], box["allowUnsandboxedCommands"]), (True, True, False))
        self.assertEqual(box["network"]["allowedDomains"], [])
        self.assertEqual(box["filesystem"]["denyRead"], ["~/"])
        self.assertIn("/worktrees/", box["filesystem"]["allowRead"][0])  # its own worktree
        self.assertFalse(any(".ssh" in d or ".config" in d for d in box["filesystem"]["allowRead"]))
        self.assertTrue(settings["permissions"]["blockReadsOutsideWorkingDirectories"])  # Read is outside the sandbox
        deny = settings["permissions"]["deny"]
        for rule in ("Read(~/.ssh/**)", "Read(~/.config/**)", "Edit(~/.config/**)", "Read(**/.env)"):
            self.assertIn(rule, deny)
        self.assertNotIn("Read(~/.local/state/**)", deny)  # worktrees and scratch dirs live there
        for kind in ("contract", "review"):  # reviewers that probe run commands too: confined the same way
            other = json.loads((self.fake / f"argv-{kind}-1.json").read_text())
            self.assertTrue(json.loads(other[other.index("--settings") + 1])["sandbox"]["failIfUnavailable"])

    def _with_test_runner(self):
        (self.repo / "Makefile").write_text("verify:\n\t@test ! -e BROKEN\n\t@[ ! -e test_calc.py ] || python3 test_calc.py\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "test runner")

    def test_tests_that_pass_on_the_original_code_are_reported_to_the_reviewer(self):
        self._with_test_runner()
        self.script("implement-1.sh", "printf 'def div(a, b):\\n    return a / b\\n' >> calc.py\n"
                                      "echo 'print(1)' > test_calc.py\n")
        rc, r = self.run_task()
        self.assertIs(self.task_state(r)["rounds"][0]["tests_catch_change"], False)
        self.assertIn("also PASS on the original code", (self.fake / "prompt-review-1.txt").read_text())
        self.assertIn("adds or edits (test_calc.py) also PASS", (self.fake / "prompt-review-1.txt").read_text())

    def test_tests_that_fail_on_the_original_code_count_as_evidence(self):
        self._with_test_runner()
        self.script("implement-1.sh", "printf 'def div(a, b):\\n    return a / b\\n' >> calc.py\n"
                                      "echo 'import calc; assert calc.div(4, 2) == 2' > test_calc.py\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (0, "merged"))
        self.assertIs(self.task_state(r)["rounds"][0]["tests_catch_change"], True)
        self.assertNotIn("also PASS on the original code", (self.fake / "prompt-review-1.txt").read_text())
        self.assertEqual(self.git("worktree", "list").count("ageha-strength"), 0)  # the side worktree is gone

    def test_a_change_without_tests_is_not_measured(self):
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        rc, r = self.run_task()
        self.assertNotIn("tests_catch_change", self.task_state(r)["rounds"][0])

    def test_an_implementer_over_the_token_budget_stops_with_its_own_reason_and_keeps_the_work(self):
        Path(self.env["AGENTKIT_CONFIG"]).write_text(json.dumps({"task_token_budget": 1000}))
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        self.script("implement-1.result.json", json.dumps({
            "type": "result", "is_error": False, "session_id": "s", "result": "done",
            "usage": {"input_tokens": 900, "output_tokens": 200, "cache_read_input_tokens": 50000}}))
        rc, r = self.run_task()
        st = self.task_state(r)
        self.assertEqual((r["status"], st["stop_reason"], st["tokens_used"]), ("escalated", "budget", 1100))
        self.assertIn("x = 1", Path(st["final_patch"]).read_text())
        self.assertEqual(self.calls("review"), 0)

    def test_within_the_budget_cache_reads_do_not_count(self):
        Path(self.env["AGENTKIT_CONFIG"]).write_text(json.dumps({"task_token_budget": 1000}))
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        self.script("implement-1.result.json", json.dumps({
            "type": "result", "is_error": False, "session_id": "s", "result": "done",
            "usage": {"input_tokens": 400, "output_tokens": 100, "cache_read_input_tokens": 500000}}))
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"], self.task_state(r)["tokens_used"]), (0, "merged", 500))

    def test_a_task_that_needs_a_person_sends_the_configured_notification(self):
        sent = Path(self.tmp.name) / "sent.txt"
        Path(self.env["AGEHA_MODELS_OVERLAY"]).write_text(json.dumps(
            {"notify_command": ["sh", "-c", f'printf "%s|%s" "$0" "$1" > {sent}', "{title}", "{body}"]}))
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        for i in (1, 2, 3):
            self.script(f"review-{i}.json", json.dumps(fail_review(1)))
        rc, r = self.run_task()
        self.assertNotEqual(r["status"], "merged")
        title, body = sent.read_text().split("|", 1)
        self.assertEqual(title, "ageha: Add div")
        self.assertTrue(body.strip())

    def test_a_merged_task_sends_nothing(self):
        sent = Path(self.tmp.name) / "sent.txt"
        Path(self.env["AGEHA_MODELS_OVERLAY"]).write_text(json.dumps(
            {"notify_command": ["sh", "-c", f"touch {sent}"]}))
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual(r["status"], "merged")
        self.assertFalse(sent.exists())

    def test_a_contract_the_architect_cannot_repair_stops_before_implementation_keeping_the_branch(self):
        self.script("contract-1.json", json.dumps({"agree": False, "issues": ["no acceptance criteria"]}))
        rc, r = self.run_task()  # the fake architect's default amendment is invalid, so it is refused
        self.assertEqual((rc, r["status"], r["stop_reason"]), (4, "escalated", "contract_rejected"), r)
        self.assertIn("no acceptance criteria", r["message"])
        self.assertIn("amendment was refused", r["message"])
        self.assertEqual(self.calls("implement"), 0)
        self.assertEqual(r["owner"], "architect")
        self.assertNotEqual(self.git("branch", "--list", f"agent/{r['task']}"), "")  # kept for `ageha resume`

    def test_contract_advice_does_not_block_and_reaches_implementer(self):
        self.script("contract-1.json", json.dumps({"agree": True, "issues": [
            {"kind": "advice", "criterion": "AC1", "detail": "consider negative inputs"}]}))
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (0, "merged"), r)
        self.assertGreaterEqual(self.calls("implement"), 1)
        prompt = (self.fake / "prompt-implement-1.txt").read_text()
        self.assertIn("Reviewer advice (optional, do not widen scope):", prompt)
        self.assertIn("- advice: AC1: consider negative inputs", prompt)
        self.assertEqual(self.task_state(r)["contract"]["advice"], ["advice: AC1: consider negative inputs"])

    def test_contract_blocking_issue_still_rejects_and_advice_stays_out_of_message(self):
        self.script("contract-1.json", json.dumps({"agree": False, "issues": [
            {"kind": "untestable", "criterion": "AC1", "quote": "Add div(a, b).", "detail": "no command verifies it"},
            {"kind": "advice", "criterion": "AC2", "quote": "", "detail": "ADVICE-ONLY"}]}))
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (4, "escalated"))
        self.assertIn("AC1", r["message"])
        self.assertNotIn("ADVICE-ONLY", r["message"])
        self.assertEqual(self.calls("implement"), 0)

    def test_contract_schema_sent_to_reviewer_requires_named_issue_fields(self):
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        self.run_task()
        argv = json.loads((self.fake / "argv-contract-1.json").read_text())
        schema = json.loads(argv[argv.index("--json-schema") + 1])
        self.assertEqual(schema["required"], ["agree", "issues"])
        self.assertFalse(schema["additionalProperties"])
        item = schema["properties"]["issues"]["items"]
        self.assertEqual(item["required"], ["kind", "criterion", "quote", "detail"])
        self.assertFalse(item["additionalProperties"])
        self.assertEqual(item["properties"]["kind"]["enum"],
                         ["untestable", "contradictory", "missing_for_goal", "unsafe", "decision_conflict", "advice"])
        self.assertEqual(item["properties"]["criterion"]["type"], "string")
        self.assertEqual(item["properties"]["detail"]["type"], "string")

    def test_review_feedback_loop_resumes_implementer_session(self):
        self.script("implement-1.sh", "echo 'def div(a, b): return a // b' >> calc.py\n")
        self.script("review-1.json", json.dumps(FAIL_REVIEW))
        self.script("implement-2.sh", "echo '# handles zero' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"], r["rounds"]), (0, "merged", 2), r)
        argv2 = json.loads((self.fake / "argv-implement-2.json").read_text())
        self.assertIn("--resume", argv2)
        prompt2 = (self.fake / "prompt-implement-2.txt").read_text()
        self.assertIn("b=0 unhandled", prompt2)
        self.assertNotIn("title: Add div", prompt2)  # resuming runtime gets feedback alone, not the spec again

    def test_non_resuming_pinned_implementer_gets_spec_and_feedback_in_round_2(self):
        Path(self.env["AGEHA_MODELS_OVERLAY"]).write_text(json.dumps(
            {"roles": {"implement": "agy", "review": "claude"}}))
        self.script("contract-1.json", json.dumps({"agree": True, "issues": [
            {"kind": "advice", "criterion": "AC1", "detail": "keep zero safe"}]}))
        self.script("agy-review-1.sh", "echo 'def div(a, b): return a // b' >> calc.py\n")
        self.script("review-1.json", json.dumps(FAIL_REVIEW))
        self.script("agy-review-2.sh", "echo '# handles zero' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"], r["rounds"]), (0, "merged", 2), r)
        self.assertEqual(self.task_state(r)["team"]["implementer"], "agy")
        self.assertEqual(self.calls("implement"), 0)  # default implementer was not called
        prompt2 = (self.fake / "agy-prompt-2.txt").read_text()
        self.assertIn("title: Add div", prompt2)
        self.assertIn("Add div(a, b).", prompt2)
        self.assertIn("keep zero safe", prompt2)
        self.assertIn("b=0 unhandled", prompt2)
        self.assertLess(prompt2.index("Add div(a, b)."), prompt2.index("b=0 unhandled"))

    def test_non_resuming_implementer_gets_spec_after_verify_failure_and_no_changes(self):
        Path(self.env["AGEHA_MODELS_OVERLAY"]).write_text(json.dumps(
            {"roles": {"implement": "agy", "review": "claude"}}))
        # round 1: no changes -> round 2: breaks verify -> round 3: fixes verify and merges
        self.script("agy-review-2.sh", "echo 'def div(a, b): return a // b' >> calc.py; touch BROKEN\n")
        self.script("agy-review-3.sh", "rm BROKEN\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"], r["rounds"]), (0, "merged", 3), r)
        prompt2 = (self.fake / "agy-prompt-2.txt").read_text()
        self.assertIn("Add div(a, b).", prompt2)
        self.assertIn("You made no changes", prompt2)
        prompt3 = (self.fake / "agy-prompt-3.txt").read_text()
        self.assertIn("Add div(a, b).", prompt3)
        self.assertIn("make verify", prompt3)
        self.assertNotIn("You made no changes", prompt3)  # round 3 gets base prompt + round 3 instruction, not round 2's

    def test_non_resuming_implementer_gets_spec_after_acceptance_failure(self):
        self.spec.write_text(
            "---\ntitle: Add div\nallowed_paths:\n  - calc.py\nacceptance:\n  - grep -q 'handles zero' calc.py\n---\n\nAdd div(a, b).\n")
        Path(self.env["AGEHA_MODELS_OVERLAY"]).write_text(json.dumps(
            {"roles": {"implement": "agy", "review": "claude"}}))
        self.script("agy-review-1.sh", "echo 'def div(a, b): return a // b' >> calc.py\n")
        self.script("agy-review-2.sh", "echo '# handles zero' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"], r["rounds"]), (0, "merged", 2), r)
        prompt2 = (self.fake / "agy-prompt-2.txt").read_text()
        self.assertIn("Add div(a, b).", prompt2)
        self.assertIn("acceptance check", prompt2)

    def test_codex_pinned_implementer_runs_and_gets_spec_and_feedback_in_round_2(self):
        Path(self.env["AGEHA_MODELS_OVERLAY"]).write_text(json.dumps(
            {"roles": {"implement": "codex", "review": "claude"}}))
        self.script("codex-review-1.sh", "echo 'def div(a, b): return a // b' >> calc.py\n")
        self.script("review-1.json", json.dumps(FAIL_REVIEW))
        self.script("codex-review-2.sh", "echo '# handles zero' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"], r["rounds"]), (0, "merged", 2), r)
        self.assertEqual(self.task_state(r)["team"]["implementer"], "codex")
        self.assertEqual(self.calls("implement"), 0)
        argv1 = json.loads((self.fake / "codex-argv-1.json").read_text())
        self.assertNotIn("--output-schema", argv1)
        self.assertIn("workspace-write", argv1)
        prompt2 = (self.fake / "codex-prompt-2.txt").read_text()
        self.assertIn("title: Add div", prompt2)
        self.assertIn("Add div(a, b).", prompt2)
        self.assertIn("b=0 unhandled", prompt2)
        self.assertLess(prompt2.index("Add div(a, b)."), prompt2.index("b=0 unhandled"))

    def test_derived_non_resuming_implementer_without_pins_gets_spec_in_round_2(self):
        # No `roles` pin: disabling the claude-code models derives a non-resuming implementer from traits.
        Path(self.env["AGEHA_MODELS_OVERLAY"]).write_text(json.dumps(
            {"models": {"impl": {"disabled": True}, "claude": {"disabled": True}}}))
        # Derived team: codex (tool_use=3 > agy's 2) implements; agy (different family) reviews; codex reviews contract.
        self.script("codex-review-1.json", json.dumps({"agree": True, "issues": []}))  # contract review
        self.script("codex-review-2.sh", "echo 'def div(a, b): return a // b' >> calc.py\n")  # implement round 1
        self.script("agy-review-1.json", json.dumps({"verdict": "proceed", "reasons": []}))  # intent review
        self.script("agy-review-2.json", json.dumps(FAIL_REVIEW))  # code review round 1
        self.script("codex-review-3.sh", "echo '# handles zero' >> calc.py\n")  # implement round 2
        self.script("agy-review-3.json", json.dumps({"verdict": "approve", "findings": [], "previous": []}))
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"], r["rounds"]), (0, "merged", 2), r)
        self.assertEqual(self.task_state(r)["team"]["implementer"], "codex")
        prompt2 = (self.fake / "codex-prompt-3.txt").read_text()
        self.assertIn("title: Add div", prompt2)
        self.assertIn("Add div(a, b).", prompt2)
        self.assertIn("b=0 unhandled", prompt2)

    def test_bad_role_pin_stops_before_calling_any_model(self):
        Path(self.env["AGEHA_MODELS_OVERLAY"]).write_text(json.dumps({"roles": {"review": "no-such-model"}}))
        p = subprocess.run([str(AGENT_TASK), "run", "-C", str(self.repo), "--mode", "local", str(self.spec)],
                           capture_output=True, text=True, env=self.env)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("review", p.stderr)
        self.assertIn("no-such-model", p.stderr)
        self.assertEqual((self.calls("contract"), self.calls("implement"), self.calls("review")), (0, 0, 0))
        self.assertFalse((self.state / "tasks").exists())
        self.assertEqual(self.git("branch", "--list", "agent/*"), "")

    def test_verify_failure_is_fed_back_and_reviewer_not_called(self):
        self.script("implement-1.sh", "echo x >> calc.py; touch BROKEN\n")
        self.script("implement-2.sh", "rm BROKEN\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (0, "merged"), r)
        self.assertEqual(self.calls("review"), 1)  # only after verify passed in round 2
        self.assertIn("make verify", (self.fake / "prompt-implement-2.txt").read_text())

    def test_converging_work_goes_on_past_three_rounds_and_merges(self):
        for n, blocking in ((1, 3), (2, 2), (3, 1)):  # lifecycle/S3: progress, not a round budget, keeps it going
            self.script(f"implement-{n}.sh", f"echo '# try {n}' >> calc.py\n")
            self.script(f"review-{n}.json", json.dumps(fail_review(blocking)))
        self.script("implement-4.sh", "echo '# try 4' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"], r["rounds"]), (0, "merged", 4), r)

    def test_the_runaway_rail_stops_work_that_converges_forever(self):
        from agentkit import task as taskmod
        rail = taskmod.tunables.value("round_rail")
        for n in range(1, rail + 1):
            self.script(f"implement-{n}.sh", f"echo '# try {n}' >> calc.py\n")
            self.script(f"review-{n}.json", json.dumps(fail_review(rail + 1 - n)))
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"], r["rounds"], r["stop_reason"]), (4, "escalated", rail, "max_rounds"))
        self.assertIsNotNone(r["worktree"])  # kept for inspection
        self.assertIn(f"# try {rail}", Path(r["final_patch"]).read_text())  # the work is also saved as a patch
        self.assertEqual(self.git("rev-list", "--count", "main"), "1")

    def test_stops_early_when_blocking_findings_do_not_decrease(self):
        for n in (1, 2, 3):
            self.script(f"implement-{n}.sh", f"echo '# try {n}' >> calc.py\n")
            self.script(f"review-{n}.json", json.dumps(fail_review(2)))
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"], r["rounds"], r["stop_reason"]), (4, "escalated", 2, "no_progress"), r)
        self.assertEqual(self.calls("implement"), 2)  # the third round was not spent

    def test_blocking_without_reproduction_does_not_block(self):
        self.script("review-1.json", json.dumps({"verdict": "request_changes", "findings": [
            {**FAIL_REVIEW["findings"][0], "basis": "spec", "reproduction": "  "}]}))
        self.script("implement-1.sh", "echo '# x' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"], r["rounds"]), (0, "merged", 1), r)
        f = self.task_state(r)["rounds"][0]["review"]["findings"][0]
        self.assertEqual((f["severity"], f["downgraded"]), ("minor", "blocking needs a reproduction"))

    def test_a_spec_finding_naming_no_declared_guarantee_does_not_block(self):
        self.spec.write_text(SPEC + "\n## Guarantees\n- G1: div never divides by zero\n")
        self.script("implement-1.sh", "echo '# x' >> calc.py\n")
        self.script("review-1.json", json.dumps(NO_GUARANTEE_REVIEW))
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"], r["rounds"]), (0, "merged", 1), r)
        f = self.task_state(r)["rounds"][0]["review"]["findings"][0]
        self.assertEqual((f["severity"], f["downgraded"]), ("minor", "names no declared guarantee"))
        self.assertIn(GUARANTEE_PARAGRAPH, (self.fake / "prompt-review-1.txt").read_text())

    def test_the_same_review_still_blocks_a_spec_without_guarantees(self):
        self.script("implement-1.sh", "echo '# x' >> calc.py\n")
        self.script("review-1.json", json.dumps(NO_GUARANTEE_REVIEW))
        rc, r = self.run_task()
        review = self.task_state(r)["rounds"][0]["review"]
        self.assertEqual(review["verdict"], "request_changes")
        self.assertEqual(review["findings"][0]["severity"], "blocking")
        self.assertNotIn("downgraded", review["findings"][0])
        self.assertNotIn(GUARANTEE_PARAGRAPH, (self.fake / "prompt-review-1.txt").read_text())

    def test_base_moving_under_the_work_is_resolved_by_the_implementer_not_a_human(self):
        # implementing round 1 races a conflicting commit on main; the merge gate cannot rebase, so the work is
        # carried onto the new main with conflict markers and the implementer resolves them in a resumed task
        self.script("implement-1.sh", "printf 'def add(a, b):\\n    return a + b  # mine\\n' > calc.py\n"
                    f"printf 'def add(a, b):\\n    return b + a  # main\\n' > {self.repo}/calc.py\n"
                    f"git -C {self.repo} commit -qam 'main moved'\n")
        self.script("implement-2.sh", "grep -q '<<<<<<<' calc.py && "
                    "printf 'def add(a, b):\\n    return b + a  # main and mine\\n' > calc.py\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (0, "merged"), r)
        state = self.task_state(r)
        first = json.loads((self.state / "tasks" / state["resumed_from"] / "task.json").read_text())
        self.assertEqual(first["stop_reason"], "rebase_conflict")
        prompt = (self.fake / "prompt-implement-2.txt").read_text()
        self.assertIn("conflict markers", prompt)
        self.assertIn("calc.py", prompt)
        self.assertIn("main and mine", self.git("show", "main:calc.py"))

    def test_human_approval_that_conflicts_returns_at_once_and_hands_the_work_back(self):
        # a person approves while the base has moved with a conflicting change: the approval does not chase the
        # conflict in-process (no resume is started); the task waits again as needs_human / rebase_conflict,
        # and the message says how to hand the work back
        self.script("implement-1.sh", "printf 'def add(a, b):\\n    return a + b  # mine\\n' > calc.py\n"
                    "echo 'x = 1' > other.py\n")  # other.py: not allowed, so the task waits for a human
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (3, "needs_human"), r)
        tid = r["task"]
        (self.repo / "calc.py").write_text("def add(a, b):\n    return b + a  # main\n")
        self.git("commit", "-qam", "main moved")
        # the first run already notified (legitimately); the approval must not, so the overlay comes after it
        sent = Path(self.tmp.name) / "sent.txt"
        Path(self.env["AGEHA_MODELS_OVERLAY"]).write_text(json.dumps(
            {"notify_command": ["sh", "-c", f"touch {sent}"]}))
        from agentkit import events, human, store, task
        env = {k: v for k, v in self.env.items()
               if k.startswith(("AGENTKIT_", "AGEHA_", "GIT_", "FAKE_", "AGENTTRACE_"))}
        env.update({"LANGFUSE_HOST": "https://langfuse.test", "LANGFUSE_PUBLIC_KEY": "pk-test",
                    "LANGFUSE_SECRET_KEY": "sk-test"})  # synthetic keys: tracing is on, but the export must stay mocked
        out = io.StringIO()
        # a person at a terminal: the merge entry point's human check passes (G1)
        with mock.patch.dict(os.environ, env), mock.patch.object(human, "human_terminal", return_value=True), \
                mock.patch("urllib.request.urlopen") as urlopen, \
                redirect_stdout(out):
            store.ROOT, old_root = self.state, store.ROOT
            try:
                code = task.approve(tid)
                t = store.load(tid)
                gate = [e for e in events.for_task(tid)
                        if e.type == "needs_human" and e.payload.get("gate_failure")]
            finally:
                store.ROOT = old_root
        self.assertEqual(code, 3)
        self.assertEqual((t.status.value, t.stop_reason), ("needs_human", "rebase_conflict"))
        self.assertIn(f"ageha resume {tid}", t.message)
        self.assertIn(f"ageha resume {tid}", out.getvalue())  # the hand-back instruction reaches the terminal
        self.assertTrue(gate)  # the conflicting approval is logged as a needs_human gate failure
        self.assertFalse(urlopen.called)  # no trace export: the approval returned at once, nothing waited on Langfuse
        self.assertEqual(len(list((self.state / "tasks").iterdir())), 1)  # no resumed task was started
        self.assertEqual(self.calls("implement"), 1)
        self.assertEqual(self.git("rev-list", "--count", "main"), "2")  # nothing was merged
        self.assertFalse(sent.exists())  # the person is at the terminal: no notification was sent, nothing waited on one

    def test_a_resumed_tasks_second_conflict_stops_instead_of_chasing(self):
        # the base keeps moving under the resumed work: the second conflict stops the task for a human
        # (needs_human / rebase_conflict) instead of starting another in-process resume
        self.script("implement-1.sh", "printf 'def add(a, b):\\n    return a + b  # mine\\n' > calc.py\n"
                    f"printf 'def add(a, b):\\n    return b + a  # main\\n' > {self.repo}/calc.py\n"
                    f"git -C {self.repo} commit -qam 'main moved'\n")
        self.script("implement-2.sh", "printf 'def add(a, b):\\n    return b + a  # main and mine\\n' > calc.py\n"
                    f"printf 'def add(a, b):\\n    return b + a  # main again\\n' > {self.repo}/calc.py\n"
                    f"git -C {self.repo} commit -qam 'main moved again'\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"], r["stop_reason"]), (3, "needs_human", "rebase_conflict"), r)
        self.assertIn("rebase onto", r["message"])
        state = self.task_state(r)
        self.assertIsNotNone(state["resumed_from"])  # the stopped task is the resumed one
        first = json.loads((self.state / "tasks" / state["resumed_from"] / "task.json").read_text())
        self.assertEqual(first["stop_reason"], "rebase_conflict")
        self.assertEqual(len(list((self.state / "tasks").iterdir())), 2)  # no third task was started
        self.assertEqual(self.calls("implement"), 2)
        self.assertEqual(self.git("rev-list", "--count", "main"), "3")  # nothing was merged

    def test_policy_routes_test_weakening_to_human(self):
        (self.repo / "test_calc.py").write_text("assert True\nassert 1 == 1\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "tests")
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py; printf 'assert True\\n' > test_calc.py\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (3, "needs_human"))
        self.assertTrue(any("tests weakened" in x for x in r["human_reasons"]), r)
        self.assertEqual(self.git("rev-list", "--count", "main"), "2")  # not merged

    def test_policy_routes_judge_change_to_human(self):
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py; printf 'verify:\\n\\ttrue\\n' > Makefile\n")
        rc, r = self.run_task()
        self.assertEqual(r["status"], "needs_human")
        self.assertTrue(any("judge: Makefile" in x for x in r["human_reasons"]), r)

    def test_reviewer_cannot_change_the_code(self):
        # the reviewer dirties the worktree while requesting changes; implement's next round must not carry it in
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        self.script("review-1.sh", "echo 'evil = 1' >> calc.py; touch probe.py\n")
        self.script("review-1.json", json.dumps(FAIL_REVIEW))
        self.script("implement-2.sh", "echo 'y = 2' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual(r["status"], "merged")
        self.assertNotIn("evil", (self.repo / "calc.py").read_text())
        self.assertFalse((self.repo / "probe.py").exists())

    def test_rebases_onto_advanced_main_and_reverifies(self):
        # main moves on while the task runs (simulated inside implement's step)
        self.script("implement-1.sh", f"echo 'x = 1' >> calc.py; git -C {self.repo} commit -q --allow-empty -m concurrent\n")
        rc, r = self.run_task()
        self.assertEqual(r["status"], "merged", r)
        self.assertEqual(self.git("log", "-2", "--format=%s").splitlines()[1], "concurrent")

    def test_verify_failing_after_rebase_blocks_merge(self):
        # each side passes alone; together they fail -> must not merge
        (self.repo / "Makefile").write_text("verify:\n\t@! (grep -q 'x = 1' calc.py && test -e B)\n")
        self.git("commit", "-qam", "combined check")
        self.script("implement-1.sh", f"echo 'x = 1' >> calc.py; touch {self.repo}/B; "
                                 f"git -C {self.repo} add B; git -C {self.repo} commit -qm concurrent-B\n")
        rc, r = self.run_task()
        self.assertEqual(r["status"], "needs_human", r)
        self.assertIn("fails on the rebased code", r["message"])
        self.assertNotIn("x = 1", (self.repo / "calc.py").read_text())

    def test_verify_output_on_the_rebased_code_never_carries_an_added_key(self):  # G11
        (self.repo / "Makefile").write_text("verify:\n\t@cat calc.py; ! test -e B\n")
        self.git("commit", "-qam", "printing check")
        self.script("implement-1.sh", f"echo 'K = \"{AWS_KEY}\"' >> calc.py; touch {self.repo}/B; "
                                      f"git -C {self.repo} add B; git -C {self.repo} commit -qm concurrent-B\n")
        p = subprocess.run([str(AGENT_TASK), "run", "-C", str(self.repo), "--mode", "local", str(self.spec)],
                           capture_output=True, text=True, env=self.env)
        result = p.stdout[p.stdout.index("{\n"):]
        r = json.loads(result)
        self.assertEqual(r["status"], "needs_human", r)
        self.assertIn("fails on the rebased code", r["message"])
        self.assertIn("<redacted:aws-access-key>", r["message"])
        self.assertNotIn(AWS_KEY, result)
        self.assertEqual(r["human_reasons"], ["secret?: calc.py: aws-access-key"])
        gate = task_events(self.state, r["task"], "needs_human")
        self.assertTrue(gate)
        self.assertFalse(any(AWS_KEY in e for e in gate))

    def test_a_printed_literal_is_redacted_and_resuming_removes_it(self):  # G14, G16
        (self.repo / "Makefile").write_text(
            f"verify:\n\t@{PRINT_LITERAL} calc.py; ! (test -e B && grep -q PASSWORD calc.py)\n")
        self.git("commit", "-qam", "printing check")
        self.script("implement-1.sh", f"echo 'x = 1' >> calc.py; {PASSWORD_LINE} >> calc.py; touch {self.repo}/B; "
                                      f"git -C {self.repo} add B; git -C {self.repo} commit -qm concurrent-B\n")
        p = subprocess.run([str(AGENT_TASK), "run", "-C", str(self.repo), "--mode", "local", str(self.spec)],
                           capture_output=True, text=True, env=self.env)
        result = p.stdout[p.stdout.index("{\n"):]
        r = json.loads(result)
        self.assertEqual(r["status"], "needs_human", r)
        self.assertIn("fails on the rebased code", r["message"])
        self.assertIn("<redacted:assigned-secret>", r["message"])
        self.assertIn(f"ageha resume {r['task']}", r["message"])
        self.assertNotIn(LITERAL, result)
        self.assertEqual(r["human_reasons"], ["secret?: calc.py: assigned-secret"])
        gate = task_events(self.state, r["task"], "needs_human")
        self.assertTrue(gate)
        self.assertFalse(any(LITERAL in e for e in gate))
        # the person says it is a secret: resume, and the implementer is told to remove it
        self.script("implement-2.sh", "sed -i '/^PASSWORD/d' calc.py\n")
        p = subprocess.run([str(AGENT_TASK), "resume", r["task"]], capture_output=True, text=True, env=self.env)
        r2 = json.loads(p.stdout[p.stdout.index("{\n"):])
        prompt = (self.fake / "prompt-implement-2.txt").read_text()
        self.assertIn("remove the value from the change", prompt)
        self.assertIn("- calc.py: assigned-secret", prompt)
        self.assertNotIn(LITERAL, prompt)
        self.assertEqual(r2["status"], "merged", r2)
        self.assertIn("x = 1", (self.repo / "calc.py").read_text())
        self.assertNotIn(LITERAL, (self.repo / "calc.py").read_text())

    def test_a_rebase_conflict_never_repeats_a_literal_from_the_diff(self):  # G17
        self.script("implement-1.sh",
                    "printf 'def add(a, b):\\n    return a + b  # mine\\n' > calc.py\n"
                    f"{PASSWORD_LINE} >> calc.py\n"
                    f"git commit -qam '{LITERAL}'\n"
                    f"printf 'def add(a, b):\\n    return b + a  # main\\n' > {self.repo}/calc.py\n"
                    f"git -C {self.repo} commit -qam 'main moved'\n")
        self.script("implement-2.sh", "grep -q '<<<<<<<' calc.py && "
                    "printf 'def add(a, b):\\n    return b + a  # main and mine\\n' > calc.py\n")
        p = subprocess.run([str(AGENT_TASK), "run", "-C", str(self.repo), "--mode", "local", str(self.spec)],
                           capture_output=True, text=True, env=self.env)
        result = p.stdout[p.stdout.index("{\n"):]
        r = json.loads(result)
        self.assertEqual(r["status"], "merged", r)
        self.assertNotIn(LITERAL, result)
        first_id = self.task_state(r)["resumed_from"]
        first = json.loads((self.state / "tasks" / first_id / "task.json").read_text())
        self.assertEqual(first["stop_reason"], "rebase_conflict")
        self.assertNotIn(LITERAL, json.dumps(first))
        # once resumed, the first task's message says "superseded by ..."; its stopped event keeps the stop message
        stopped = task_events(self.state, first_id, "stopped")
        self.assertTrue(stopped)
        self.assertTrue(all("rebase onto" in e and "<redacted:assigned-secret>" in e and LITERAL not in e
                            for e in stopped), stopped)

    def test_a_kept_hit_names_the_path_in_the_rebased_code(self):  # G18
        (self.repo / "calc.py").write_text("def add(a, b):\n    return a + b\n"
                                           + "".join(f"\n\ndef f{i}():\n    return {i}\n" for i in range(4)))
        (self.repo / "Makefile").write_text(
            f"verify:\n\t@({PRINT_LITERAL} renamed.py 2>/dev/null || true); "
            "! (test -e B && grep -q PASSWORD renamed.py)\n")
        self.git("commit", "-qam", "longer calc, printing check")
        self.script("implement-1.sh", f"{PASSWORD_LINE} >> calc.py; git -C {self.repo} mv calc.py renamed.py; "
                                      f"touch {self.repo}/B; git -C {self.repo} add B; "
                                      f"git -C {self.repo} commit -qm 'rename and B'\n")
        p = subprocess.run([str(AGENT_TASK), "run", "-C", str(self.repo), "--mode", "local", str(self.spec)],
                           capture_output=True, text=True, env=self.env)
        result = p.stdout[p.stdout.index("{\n"):]
        r = json.loads(result)
        self.assertEqual(r["status"], "needs_human", r)
        self.assertIn("fails on the rebased code", r["message"])
        self.assertEqual(r["human_reasons"], ["secret?: renamed.py: assigned-secret"])
        self.assertNotIn(LITERAL, result)
        gate = task_events(self.state, r["task"], "needs_human")
        self.assertTrue(gate)
        self.assertFalse(any(LITERAL in e for e in gate))

    def test_two_literals_on_one_line_are_both_redacted(self):  # G22
        (self.repo / "Makefile").write_text(
            "verify:\n\t@grep PASSWORD calc.py | grep -o '\"[^\"]*\"' | tr -d '\"'; "
            "! (test -e B && grep -q PASSWORD calc.py)\n")
        self.git("commit", "-qam", "printing check")
        line = f"printf 'PASSWORD = \"%s\"; API_TOKEN = \"%s\"\\n' '{LITERAL}' '{LITERAL_B}'"
        self.script("implement-1.sh", f"{line} >> calc.py; touch {self.repo}/B; "
                                      f"git -C {self.repo} add B; git -C {self.repo} commit -qm concurrent-B\n")
        p = subprocess.run([str(AGENT_TASK), "run", "-C", str(self.repo), "--mode", "local", str(self.spec)],
                           capture_output=True, text=True, env=self.env)
        result = p.stdout[p.stdout.index("{\n"):]
        r = json.loads(result)
        self.assertEqual(r["status"], "needs_human", r)
        self.assertIn("fails on the rebased code", r["message"])
        self.assertIn("<redacted:assigned-secret>", r["message"])
        self.assertEqual(r["human_reasons"], ["secret?: calc.py: assigned-secret"])
        gate = task_events(self.state, r["task"], "needs_human")
        self.assertTrue(gate)
        for literal in (LITERAL, LITERAL_B):
            self.assertNotIn(literal, result)
            self.assertFalse(any(literal in e for e in gate))

    def test_record_and_squash_message_never_hold_a_scanned_literal(self):  # G21
        # the bare literal also stands in the spec goal, so it reaches prrecord.head_lines and the squash message
        self.spec.write_text(SPEC + f"\n## Goal\n\nAdd div(a, b); {LITERAL} is retired.\n")
        self.script("implement-1.sh", f"{PASSWORD_LINE} >> calc.py\n")
        self.script("intent-1.json", json.dumps({"verdict": "proceed", "reasons": [
            {"kind": "scope", "detail": "fine", "evidence": LITERAL}]}))
        self.script("review-1.json", json.dumps({"verdict": "approve", "findings": [
            {"severity": "minor", "basis": "security", "category": "security", "summary": LITERAL,
             "evidence": "calc.py", "reproduction": "", "guarantee": ""}]}))
        rc, r = self.run_task()
        self.assertEqual(r["status"], "needs_human", r)
        self.assertEqual(r["human_reasons"], ["secret?: calc.py: assigned-secret"])
        self.assertIn(LITERAL, Path(r["state"]).read_text())  # the finding quoting the literal was really used
        record = Path(r["record"]).read_text()
        self.assertIn("<redacted:assigned-secret>", record)
        self.assertNotIn(LITERAL, record)
        msg = self.git("log", "-1", "--format=%B", self.task_state(r)["branch"])
        self.assertIn("Agent-Task: ", msg)
        self.assertIn("<redacted:assigned-secret>", msg)
        self.assertNotIn(LITERAL, msg)

    def test_a_reviewer_failure_detail_is_redacted_at_the_gate(self):  # G23
        self.script("implement-1.sh", f"{PASSWORD_LINE} >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual(r["human_reasons"], ["secret?: calc.py: assigned-secret"], r)
        tid = r["task"]
        from agentkit import store, task
        from agenttrace import otlp
        env = {k: v for k, v in self.env.items() if k.startswith(("AGENTKIT_", "AGEHA_", "GIT_", "FAKE_", "AGENTTRACE_"))}
        detail = "configured reviewer agy could not review: OSError: "
        with mock.patch.dict(os.environ, env), mock.patch.object(otlp, "load_config", return_value=None), \
                mock.patch.object(task, "_unavailable_reasons", return_value=[detail + LITERAL]), \
                redirect_stdout(io.StringIO()):
            store.ROOT, old_root = self.state, store.ROOT
            try:
                task.recheck(tid)
            finally:
                store.ROOT = old_root
        state = json.loads((self.state / "tasks" / tid / "task.json").read_text())
        self.assertIn(detail + "<redacted:assigned-secret>", state["human_reasons"])
        self.assertNotIn(LITERAL, json.dumps(state["human_reasons"]) + state["message"])
        gate = task_events(self.state, tid, "needs_human")
        self.assertTrue(any(detail + "<redacted:assigned-secret>" in e for e in gate), gate)
        self.assertFalse(any(LITERAL in e for e in gate))

    def test_dirty_main_checkout_is_not_touched(self):
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        (self.repo / "notes.txt").write_text("user work in progress")
        self.git("add", "notes.txt")
        rc, r = self.run_task()
        self.assertEqual(r["status"], "needs_human")
        self.assertIn("uncommitted changes", r["message"])
        self.assertEqual(self.git("rev-list", "--count", "main"), "1")

    def test_no_verify_entrypoint_never_auto_merges(self):
        (self.repo / "Makefile").unlink()
        self.git("commit", "-qam", "drop makefile")
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        for n in (2, 3):
            self.script(f"implement-{n}.sh", "true\n")
        rc, r = self.run_task()
        self.assertEqual(r["status"], "escalated")
        self.assertEqual(self.calls("review"), 0)

    def test_approve_refuses_without_terminal(self):
        p = subprocess.run([str(AGENT_TASK), "approve", "x"], capture_output=True, text=True, env=self.env)
        self.assertEqual(p.returncode, 2)
        self.assertIn("interactive terminal", p.stderr)

    def test_stats_reports_revert(self):
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        rc, r = self.run_task()
        self.git("revert", "--no-edit", r["merge_commit"])
        p = subprocess.run([str(AGENT_TASK), "stats"], capture_output=True, text=True, env=self.env)
        self.assertIn("merged: 1, reverted: 1", p.stdout)
        self.assertIn("revert rate: 100.0%", p.stdout)

    def test_invalid_spec_is_rejected_before_any_work(self):
        self.spec.write_text("# no front matter\n")
        p = subprocess.run([str(AGENT_TASK), "run", "-C", str(self.repo), str(self.spec)],
                           capture_output=True, text=True, env=self.env)
        self.assertEqual(p.returncode, 2)
        self.assertEqual(self.calls("contract"), 0)


class ApproveHumanCheckTest(RepoFixture):
    """The human check at the merge entry point: task.approve refuses a non-human (G1) and an
    unknown channel, records nothing on a refusal, and carries the channel on the approved event (G4)."""

    def waiting_task(self):
        self.script("implement-1.sh", "echo 'x = 1' > other.py\n")  # other.py: not allowed -> a human decides
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (3, "needs_human"), r)
        return r["task"]

    def _env(self):
        return {k: v for k, v in self.env.items()
                if k.startswith(("AGENTKIT_", "AGEHA_", "GIT_", "FAKE_", "AGENTTRACE_"))}

    @contextmanager
    def no_trace(self):
        # an in-process approve opens a trace at the merge entry point; without this it could reach a real
        # Langfuse, because the env overlay does not clear ambient LANGFUSE_* keys and otlp.ENV_FILE is
        # pinned at import time. With no config the tracer stays off, as on a machine without Langfuse.
        from agenttrace import otlp
        with mock.patch.object(otlp, "load_config", return_value=None):
            yield

    def test_not_human_refuses_before_recording_or_merging(self):
        # G1: with the human check false, approval raises NotHuman and records nothing:
        # no approved event, the base ref and the task state are untouched
        tid = self.waiting_task()
        before = self.git("rev-parse", "main")
        from agentkit import events, human, store, task
        with mock.patch.dict(os.environ, self._env()), self.no_trace(), \
                mock.patch.object(human, "human_terminal", return_value=False), \
                redirect_stdout(io.StringIO()):
            store.ROOT, old_root = self.state, store.ROOT
            try:
                with self.assertRaises(human.NotHuman):
                    task.approve(tid)
                t = store.load(tid)
                approved = [e for e in events.for_task(tid) if e.type == "approved"]
            finally:
                store.ROOT = old_root
        self.assertEqual(t.status.value, "needs_human")
        self.assertEqual(approved, [])
        self.assertEqual(self.git("rev-parse", "main"), before)

    def test_unknown_channel_is_rejected_before_recording_or_merging(self):
        # G4: via must be one of the channels; the ValueError comes before anything is recorded,
        # even for a person at a terminal
        tid = self.waiting_task()
        before = self.git("rev-parse", "main")
        from agentkit import events, human, store, task
        with mock.patch.dict(os.environ, self._env()), self.no_trace(), \
                mock.patch.object(human, "human_terminal", return_value=True), \
                redirect_stdout(io.StringIO()):
            store.ROOT, old_root = self.state, store.ROOT
            try:
                with self.assertRaises(ValueError):
                    task.approve(tid, via="phone")
                t = store.load(tid)
                approved = [e for e in events.for_task(tid) if e.type == "approved"]
            finally:
                store.ROOT = old_root
        self.assertEqual(t.status.value, "needs_human")
        self.assertEqual(approved, [])
        self.assertEqual(self.git("rev-parse", "main"), before)

    def test_approval_via_chat_is_recorded_with_its_channel(self):
        # G4: the approved event carries the channel the person used; the merge itself is unchanged
        tid = self.waiting_task()
        before = self.git("rev-parse", "main")
        from agentkit import events, human, store, task
        with mock.patch.dict(os.environ, self._env()), self.no_trace(), \
                mock.patch.object(human, "human_terminal", return_value=True), \
                redirect_stdout(io.StringIO()):
            store.ROOT, old_root = self.state, store.ROOT
            try:
                code = task.approve(tid, via="chat")
                t = store.load(tid)
                approved = [e for e in events.for_task(tid) if e.type == "approved"]
            finally:
                store.ROOT = old_root
        self.assertEqual(code, 0)
        self.assertEqual(t.status.value, "merged")
        self.assertEqual([e.payload.get("via") for e in approved], ["chat"])
        self.assertNotEqual(self.git("rev-parse", "main"), before)  # it really merged

    def test_cli_refused_at_the_merge_entry_point_after_its_own_check(self):
        # G1: the CLI's early check passed (a human terminal), but by the merge entry point the predicate
        # no longer says human: the late NotHuman maps to the same refusal and exit 2, and nothing is
        # recorded or merged
        tid = self.waiting_task()
        before = self.git("rev-parse", "main")
        from agentkit import cli, events, human, store
        err = io.StringIO()
        with mock.patch.dict(os.environ, self._env()), self.no_trace(), \
                mock.patch.object(human, "human_terminal", side_effect=[True, False]), \
                mock.patch("builtins.input", return_value=tid), \
                redirect_stdout(io.StringIO()), redirect_stderr(err):
            store.ROOT, old_root = self.state, store.ROOT
            try:
                rc = cli.main(["approve", tid])
                approved = [e for e in events.for_task(tid) if e.type == "approved"]
            finally:
                store.ROOT = old_root
        self.assertEqual(rc, 2)
        self.assertIn("agent-task approve must be run by a human", err.getvalue())
        self.assertEqual(approved, [])
        self.assertEqual(self.git("rev-parse", "main"), before)


class ConsultStopTest(RepoFixture):
    """The implementer's typed consult stop: a valid final CONSULT line ends the round with reason consult,
    before verification and review, and keeps the work so far."""

    def events(self, task_id):
        con = sqlite3.connect(self.state / "events.db")
        return con.execute("SELECT type, payload FROM events WHERE task_id = ? ORDER BY seq",
                           (task_id,)).fetchall()

    def consult(self, **over):
        c = {"kind": "too-big", "evidence": "the spec needs two new modules (~600 changed lines)",
             "proposal": "split into two tasks"}
        c.update(over)
        return "CONSULT " + json.dumps(c)

    def result_json(self, text, usage=None):
        r = {"type": "result", "is_error": False, "session_id": "s", "result": text}
        if usage:
            r["usage"] = usage
        return json.dumps(r)

    def test_a_valid_consult_in_round_1_stops_before_verification_and_review(self):
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        self.script("implement-1.result.json", self.result_json(
            "The spec needs clearly more than the diff limit.\n" + self.consult(
                kind="spec-conflict", evidence='spec line 3 says "A" and line 5 says "not A"',
                proposal="drop requirement A from the spec")))
        rc, r = self.run_task()
        st = self.task_state(r)
        self.assertEqual((rc, r["status"], st["stop_reason"]), (4, "escalated", "consult"), r)
        self.assertEqual(st["rounds"][0]["consult"]["kind"], "spec-conflict")
        self.assertIn("spec-conflict: drop requirement A from the spec", r["message"])
        types = [t for t, _ in self.events(r["task"])]
        self.assertNotIn("verified", types)
        self.assertNotIn("decided", types)
        self.assertEqual([(t, json.loads(p)) for t, p in self.events(r["task"]) if t == "consulted"],
                         [("consulted", {"round": 1, "kind": "spec-conflict"})])
        self.assertEqual(self.calls("review"), 0)
        self.assertFalse((self.state / "tasks" / r["task"] / "logs" / "review-1.txt").exists())
        self.assertIn("x = 1", Path(st["final_patch"]).read_text())  # the work so far is kept

    def test_a_consult_without_changes_stops_before_the_no_changes_check(self):
        self.script("implement-1.result.json", self.result_json(self.consult(
            kind="missing-info", evidence="the Goal needs the DB schema, which the spec does not give",
            proposal="add the schema to the spec")))
        rc, r = self.run_task()
        st = self.task_state(r)
        self.assertEqual((rc, st["stop_reason"]), (4, "consult"), r)
        self.assertNotIn("outcome", st["rounds"][0])  # the no-changes check never ran
        types = [t for t, _ in self.events(r["task"])]
        self.assertNotIn("decided", types)
        self.assertNotIn("verified", types)
        self.assertEqual(self.calls("review"), 0)
        self.assertFalse(st.get("final_patch"))  # no work, no patch

    def test_a_consult_in_round_2_runs_no_second_verify_or_review(self):
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        self.script("review-1.json", json.dumps(FAIL_REVIEW))
        self.script("implement-2.result.json", self.result_json(self.consult(
            kind="wrong-assumption", evidence="the spec cites calc.py:3, but add is defined at calc.py:1",
            proposal="fix the file:line citation in the spec")))
        rc, r = self.run_task()
        st = self.task_state(r)
        self.assertEqual((rc, r["status"], st["stop_reason"], r["rounds"]), (4, "escalated", "consult", 2), r)
        self.assertEqual(st["rounds"][1]["consult"]["kind"], "wrong-assumption")
        self.assertEqual(self.calls("review"), 1)  # only the blocking review of round 1
        self.assertFalse((self.state / "tasks" / r["task"] / "logs" / "review-2.txt").exists())
        self.assertEqual([json.loads(p)["round"] for t, p in self.events(r["task"]) if t == "verified"],
                         [1])  # no verify for round 2

    def test_a_consult_wins_over_the_token_budget_and_usage_is_still_saved(self):
        Path(self.env["AGENTKIT_CONFIG"]).write_text(json.dumps({"task_token_budget": 1000}))
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        self.script("implement-1.result.json", self.result_json(
            self.consult(kind="spec-conflict", evidence="the spec requires both A and not A",
                         proposal="drop requirement A"),
            usage={"input_tokens": 900, "output_tokens": 200, "cache_read_input_tokens": 50000}))
        rc, r = self.run_task()
        st = self.task_state(r)
        self.assertEqual((r["status"], st["stop_reason"], st["tokens_used"]), ("escalated", "consult", 1100))
        self.assertIn("x = 1", Path(st["final_patch"]).read_text())
        self.assertEqual(self.calls("review"), 0)

    def test_a_malformed_consult_line_is_not_a_consult(self):
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        self.script("implement-1.result.json", self.result_json("CONSULT {this is not json"))
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (0, "merged"), r)  # the round proceeds as before
        self.assertEqual(self.calls("review"), 1)
        self.assertNotIn("consult", self.task_state(r)["rounds"][0])


class ParseConsultTest(unittest.TestCase):
    """parse_consult (pure function): only a well-formed last non-empty CONSULT line is a consult."""

    def line(self, **over):
        c = {"kind": "spec-conflict", "evidence": "spec A vs B", "proposal": "drop B"}
        c.update(over)
        return "CONSULT " + json.dumps(c)

    def test_valid_line_at_the_end_is_a_consult(self):
        self.assertEqual(parse_consult("report text\n" + self.line()),
                         {"kind": "spec-conflict", "evidence": "spec A vs B", "proposal": "drop B"})

    def test_every_known_kind_is_accepted(self):
        for kind in CONSULT_KINDS:
            self.assertEqual(parse_consult(self.line(kind=kind))["kind"], kind)

    def test_trailing_whitespace_and_blank_lines_still_count(self):
        self.assertEqual(parse_consult(self.line() + "  \n\n"),
                         {"kind": "spec-conflict", "evidence": "spec A vs B", "proposal": "drop B"})

    def test_indented_consult_line_is_not_a_consult(self):
        self.assertIsNone(parse_consult("  " + self.line()))
        self.assertIsNone(parse_consult("report text\n  " + self.line()))

    def test_consult_not_on_the_last_non_empty_line_is_none(self):
        self.assertIsNone(parse_consult(self.line() + "\nmore report text"))

    def test_malformed_json_is_none(self):
        self.assertIsNone(parse_consult("CONSULT {not json"))

    def test_non_object_json_is_none(self):
        self.assertIsNone(parse_consult("CONSULT [1, 2]"))

    def test_non_str_fields_are_none(self):
        self.assertIsNone(parse_consult("CONSULT " + json.dumps({"kind": 3, "evidence": "e", "proposal": "p"})))
        self.assertIsNone(parse_consult("CONSULT " + json.dumps({"kind": "too-big", "evidence": 3, "proposal": "p"})))
        self.assertIsNone(parse_consult("CONSULT " + json.dumps({"kind": "too-big", "evidence": "e", "proposal": 42})))
        self.assertIsNone(parse_consult("CONSULT " + json.dumps({"kind": "too-big", "proposal": "p"})))

    def test_unknown_kind_is_none(self):
        self.assertIsNone(parse_consult(self.line(kind="too-late")))

    def test_blank_evidence_or_proposal_is_none(self):
        self.assertIsNone(parse_consult(self.line(evidence="   ")))
        self.assertIsNone(parse_consult(self.line(proposal="")))

    def test_no_consult_line_is_none(self):
        for report in ("just a report", "", "\n  \n"):
            self.assertIsNone(parse_consult(report))


class DecideConsultTest(unittest.TestCase):
    def test_next_step_names_the_consult_state_and_assess_maps_onto_it(self):
        self.assertIn("consult", decide.NEXT_STEP_STATES)
        text = decide.next_step("consult")
        self.assertIn("The implementer stopped to consult", text)
        self.assertIn("rounds[-1].consult", text)
        self.assertIn("ageha resume ID --spec NEW_SPEC", text)
        a = decide.assess("escalated", "consult", [], pid_alive=False)
        self.assertEqual((a.state, a.next_step), ("consult", text))


class SpecRepairTest(RepoFixture):
    """Roadmap lifecycle/S1: the architect amends the spec inside the task; the review converges."""

    ISSUE = {"kind": "untestable", "criterion": "AC1", "quote": "Add div(a, b).", "detail": "no command verifies it"}
    BODY = "Add div(a, b).\n\n## Acceptance\n- `python3 -c 'import calc; assert calc.div(4, 2) == 2'`\n"

    def amend(self, n, body=None, paths=("calc.py", "test_calc.py")):
        self.script(f"codex-architect-{n}.json", json.dumps(
            {"allowed_paths": list(paths), "body": body or self.BODY, "answers": [{"id": "C1", "how": "added AC"}]}))

    def test_the_architect_amends_and_the_task_goes_on_to_merge(self):
        self.script("contract-1.json", json.dumps({"agree": False, "issues": [self.ISSUE]}))
        self.amend(1)
        self.script("contract-2.json", json.dumps({"agree": True, "issues": [], "previous": [
            {"id": "C1", "status": "resolved", "evidence": "AC added"}]}))
        self.script("implement-1.sh", "printf 'def div(a, b):\\n    return a // b\\n' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (0, "merged"), r)
        d = Path(r["state"]).parent
        self.assertEqual((d / "spec-r1.md").read_text(), SPEC)
        self.assertIn("## Acceptance", (d / "spec.md").read_text())
        self.assertEqual((d / "spec-r2.md").read_text(), (d / "spec.md").read_text())
        follow_up = (self.fake / "prompt-contract-2.txt").read_text()
        self.assertIn("FOLLOW-UP CONTRACT REVIEW (pass 2)", follow_up)
        self.assertIn("C1. untestable: AC1", follow_up)
        self.assertIn("+## Acceptance", follow_up)
        self.assertIn("C1: added AC", follow_up)
        self.assertIn("## Acceptance", (self.fake / "prompt-implement-1.txt").read_text())  # builds revision 2
        self.assertEqual(self.task_state(r)["contract"]["revision"], 2)

    def test_a_pass_that_resolves_nothing_stops_with_the_branch_kept(self):
        self.script("contract-1.json", json.dumps({"agree": False, "issues": [self.ISSUE]}))
        self.amend(1)
        self.script("contract-2.json", json.dumps({"agree": False, "issues": [], "previous": [
            {"id": "C1", "status": "unresolved", "evidence": "still no command"}]}))
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"], r["stop_reason"]), (4, "escalated", "contract_rejected"), r)
        self.assertIn("resolved none of the open issues", r["message"])
        self.assertEqual(self.calls("contract"), 2)
        self.assertEqual(self.calls("implement"), 0)
        self.assertTrue(Path(self.task_state(r)["worktree"]).is_dir())

    def test_new_issues_on_unchanged_text_are_advice_on_a_follow_up(self):
        self.script("contract-1.json", json.dumps({"agree": False, "issues": [self.ISSUE]}))
        self.amend(1)
        self.script("contract-2.json", json.dumps({"agree": False, "issues": [
            {"kind": "missing_for_goal", "criterion": "Goal", "quote": "Add div(a, b).", "detail": "FRESH"}],
            "previous": [{"id": "C1", "status": "resolved", "evidence": "ok"}]}))
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (0, "merged"), r)
        self.assertIn("missing_for_goal: Goal: FRESH", self.task_state(r)["contract"]["advice"])

    def test_an_amendment_that_drops_part_of_the_goal_is_refused(self):
        self.spec.write_text(SPEC + "\n## Goal\nCallers can divide two numbers.\n")
        self.script("contract-1.json", json.dumps({"agree": False, "issues": [self.ISSUE]}))
        self.amend(1, body="Add div(a, b).\n\n## Goal\nSomething else.\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (4, "escalated"), r)
        self.assertIn("'## Goal' lost: Callers can divide two numbers.", r["message"])
        self.assertIn("Callers can divide", (Path(r["state"]).parent / "spec.md").read_text())

    def test_hidden_acceptance_commands_survive_an_amendment(self):
        self.spec.write_text(SPEC.replace("---\n\n", "acceptance:\n  - 'true'\n---\n\n", 1))
        self.script("contract-1.json", json.dumps({"agree": False, "issues": [self.ISSUE]}))
        self.amend(1)
        self.script("contract-2.json", json.dumps({"agree": True, "issues": [], "previous": [
            {"id": "C1", "status": "resolved", "evidence": "ok"}]}))
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual(r["status"], "merged", r)
        self.assertIn("acceptance:", (Path(r["state"]).parent / "spec.md").read_text())
        self.assertNotIn("acceptance:", (self.fake / "codex-prompt-1.txt").read_text())

    def test_resuming_into_a_spec_the_review_rejects_keeps_the_work(self):
        self.script("review-1.json", json.dumps({"verdict": "request_changes", "findings": [
            {**FAIL_REVIEW["findings"][0], "basis": "spec-conflict", "summary": "conflict"}]}))
        self.script("implement-1.sh", "echo 'KEEP = 1' >> calc.py\n")
        rc, first = self.run_task()
        self.assertEqual(first["stop_reason"], "spec_conflict", first)
        self.spec.write_text(SPEC + "Amended after the conflict.\n")  # a new spec: reviewed again
        self.script("contract-2.json", json.dumps({"agree": False, "issues": [self.ISSUE]}))
        p = subprocess.run([str(AGENT_TASK), "resume", first["task"], "--spec", str(self.spec)],
                           capture_output=True, text=True, env=self.env)
        second = json.loads(p.stdout[p.stdout.index("{\n"):])
        self.assertEqual((second["status"], second["stop_reason"]), ("escalated", "contract_rejected"), second)
        branch = f"agent/{second['task']}"
        self.assertIn("KEEP = 1", self.git("show", f"{branch}:calc.py"))
        # the superseded task's branch stays too: a conflict the carry cannot express keeps the other side there
        self.assertIn("KEEP = 1", self.git("show", f"agent/{first['task']}:calc.py"))

    def test_uncommitted_work_left_in_a_stopped_worktree_carries_over(self):
        self.script("review-1.json", json.dumps({"verdict": "request_changes", "findings": [
            {**FAIL_REVIEW["findings"][0], "basis": "spec-conflict", "summary": "conflict"}]}))
        self.script("implement-1.sh", "echo 'KEEP = 1' >> calc.py\n")
        rc, first = self.run_task()
        (Path(first["worktree"]) / "later.py").write_text("LATER = 1\n")  # edited by hand after the stop
        p = subprocess.run([str(AGENT_TASK), "resume", first["task"]], capture_output=True, text=True, env=self.env)
        second = json.loads(p.stdout[p.stdout.index("{\n"):])
        self.assertIn("LATER = 1", self.git("show", f"agent/{second['task']}:later.py") if second["status"] != "merged"
                      else (self.repo / "later.py").read_text())

    def test_an_amendment_that_repeats_an_earlier_revision_stops_the_loop(self):
        self.script("contract-1.json", json.dumps({"agree": False, "issues": [self.ISSUE]}))
        self.amend(1, body=self.BODY + "Round down.\n")
        down = {**self.ISSUE, "quote": "Round down.", "detail": "should round up"}
        self.script("contract-2.json", json.dumps({"agree": False, "issues": [down], "previous": [
            {"id": "C1", "status": "resolved", "evidence": "ok"}]}))
        self.amend(2, body=self.BODY + "Round up.\n")
        up = {**self.ISSUE, "quote": "Round up.", "detail": "should round down"}
        self.script("contract-3.json", json.dumps({"agree": False, "issues": [up], "previous": [
            {"id": "C2", "status": "resolved", "evidence": "ok"}]}))
        self.amend(3, body=self.BODY + "Round down.\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (4, "escalated"), r)
        self.assertIn("repeats revision 2", r["message"])
        self.assertEqual(self.calls("contract"), 3)

    def test_a_re_cast_contract_reviewer_is_never_the_architect_of_the_amendment(self):
        self.script("contract-1.json", json.dumps({"agree": False, "issues": [self.ISSUE]}))
        self.amend(1)
        self.script("contract-2.result.json", LIMIT)  # the contract reviewer reaches its limit on the follow-up
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        rc, r = self.run_task()
        st = self.task_state(r)
        architect = st["context"]["amended_by"][0]
        self.assertNotEqual(st["team"]["contract"], architect, st["team"])
        follow_ups = [f for f in self.fake.glob(f"{architect}-prompt-*.txt") if "FOLLOW-UP CONTRACT" in f.read_text()]
        self.assertEqual(follow_ups, [])

    def test_a_role_no_model_in_service_can_take_stops_the_task(self):
        Path(self.env["AGEHA_MODELS_OVERLAY"]).write_text(json.dumps({"models": {"agy": {"disabled": True}}}))
        self.script("contract-1.json", json.dumps({"agree": False, "issues": [self.ISSUE]}))
        self.script("codex-limit", "")
        rc, r = self.run_task()
        self.assertNotEqual(rc, 0)
        self.assertNotEqual(json.loads((Path(r["state"])).read_text())["status"], "running", r)

    def test_a_different_issue_on_the_same_criterion_is_not_taken_for_a_repeat(self):
        self.script("contract-1.json", json.dumps({"agree": False, "issues": [self.ISSUE]}))
        self.amend(1)
        other = {**self.ISSUE, "quote": "## Acceptance", "detail": "negative divisors are not checked"}
        self.script("contract-2.json", json.dumps({"agree": False, "issues": [other], "previous": [
            {"id": "C1", "status": "resolved", "evidence": "ok"}]}))
        self.amend(2, body=self.BODY + "- `python3 -c 'import calc; assert calc.div(-4, 2) == -2'`\n")
        self.script("contract-3.json", json.dumps({"agree": True, "issues": [], "previous": [
            {"id": "C2", "status": "resolved", "evidence": "ok"}]}))
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (0, "merged"), r)

    def test_weakening_the_goal_blocks_on_a_follow_up_even_without_a_roadmap_step(self):
        self.spec.write_text(SPEC + "\n## Goal\nCallers can divide two numbers.\n")
        self.script("contract-1.json", json.dumps({"agree": False, "issues": [self.ISSUE]}))
        self.amend(1, body="Add div(a, b).\n\n## Goal\nCallers can divide two numbers.\n\n## Out of scope\n"
                           "Dividing two numbers.\n")
        self.script("contract-2.json", json.dumps({"agree": False, "issues": [
            {"kind": "decision_conflict", "criterion": "purpose", "quote": "Dividing two numbers.",
             "detail": "takes the Goal back"}],
            "previous": [{"id": "C1", "status": "resolved", "evidence": "ok"}]}))
        rc, r = self.run_task()
        self.assertNotEqual(r["status"], "merged", r)
        self.assertEqual(self.calls("implement"), 0)

    def test_an_amendment_citing_a_personal_decision_is_refused_without_repeating_the_id(self):
        self.script("contract-1.json", json.dumps({"agree": False, "issues": [self.ISSUE]}))
        self.script("codex-architect-1.json", json.dumps({"allowed_paths": ["calc.py"], "body": self.BODY,
                                                          "answers": [{"id": "C1", "how": "see:\nP-0042 says"}]}))
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (4, "escalated"), r)
        self.assertIn("cites a personal decision", r["message"])
        state = Path(r["state"]).parent
        for f in state.rglob("*"):
            if f.is_file() and f.name != "architect-1.txt":  # the raw model log stays on this machine only
                self.assertNotIn("P-0042", f.read_text(errors="replace"), f)
        self.assertEqual(self.calls("contract"), 1)  # never sent to the reviewer

    def test_fields_outside_the_amendment_schema_are_dropped(self):
        self.script("contract-1.json", json.dumps({"agree": False, "issues": [self.ISSUE]}))
        self.script("codex-architect-1.json", json.dumps({"allowed_paths": ["calc.py"], "body": self.BODY, "answers": [
            {"id": "C1", "how": "added AC", "P-9876": "extra"}]}))
        self.script("contract-2.json", json.dumps({"agree": True, "issues": [], "previous": [
            {"id": "C1", "status": "resolved", "evidence": "ok"}]}))
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual(r["status"], "merged", r)
        db = sqlite3.connect(self.state / "events.db")
        events = "\n".join(row[0] for row in db.execute("SELECT payload FROM events WHERE task_id=?", (r["task"],)))
        db.close()
        self.assertIn("added AC", events)  # the answers are recorded: the check below is not vacuous
        self.assertNotIn("P-9876", events + (self.fake / "prompt-contract-2.txt").read_text())

    def test_an_amended_spec_gets_a_fresh_intent_review_on_resume(self):
        self.script("implement-1.sh", "echo 'KEEP = 1' >> calc.py\n")
        self.script("review-1.json", json.dumps({"verdict": "request_changes", "findings": [
            {**FAIL_REVIEW["findings"][0], "basis": "spec-conflict", "summary": "conflict"}]}))
        rc, first = self.run_task()
        self.assertEqual(self.calls("intent"), 1)
        (self.state / "contract-accepted.json").unlink()  # the same spec is reviewed again
        self.script("contract-2.json", json.dumps({"agree": False, "issues": [self.ISSUE]}))
        self.amend(2)  # architect call 1 was the first run's (refused) answer to its spec conflict
        self.script("contract-3.json", json.dumps({"agree": True, "issues": [], "previous": [
            {"id": "C1", "status": "resolved", "evidence": "ok"}]}))
        p = subprocess.run([str(AGENT_TASK), "resume", first["task"]], capture_output=True, text=True, env=self.env)
        second = json.loads(p.stdout[p.stdout.index("{\n"):])
        self.assertEqual(second["status"], "merged", second)
        self.assertEqual(self.calls("intent"), 2)  # revision 2 was judged, not the old verdict reused
        self.assertNotIn("carried_intent", self.task_state(second)["context"])

    def test_a_spec_stopped_task_cannot_be_approved(self):
        self.script("contract-1.json", json.dumps({"agree": False, "issues": [self.ISSUE]}))
        rc, r = self.run_task()
        code = ("import sys; from unittest import mock; from agentkit import human, task\n"
                "with mock.patch.object(human, 'human_terminal', return_value=True):\n"
                f"    task.approve({r['task']!r})\n")
        p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=self.env,
                           cwd=str(Path(__file__).resolve().parent.parent))
        self.assertIn("stopped at the spec review", p.stderr)


class InTaskRedesignTest(RepoFixture):
    """Roadmap lifecycle/S2: a consult, an intent redesign or a spec conflict goes to the architect; after the
    amendment passes the contract review, the implementer continues in the same task and worktree."""

    BODY = "Add div(a, b).\n\n## Out of scope\nNegative divisors.\n"
    RESOLVED = {"agree": True, "issues": []}

    def amend(self, n, body=None):
        self.script(f"codex-architect-{n}.json", json.dumps(
            {"allowed_paths": ["calc.py", "test_calc.py"], "body": body or self.BODY,
             "answers": [{"id": "D1", "how": "negative divisors are out of scope"}]}))

    def result_json(self, text):
        return json.dumps({"type": "result", "is_error": False, "session_id": "s", "result": text})

    def test_a_consult_is_answered_by_the_architect_and_the_work_goes_on(self):
        self.script("implement-1.sh", "echo 'PART = 1' >> calc.py\n")
        self.script("implement-1.result.json", self.result_json("stopping\nCONSULT " + json.dumps(
            {"kind": "missing-info", "evidence": "the Goal says nothing about negative divisors",
             "proposal": "state whether negative divisors are in scope"})))
        self.amend(1)
        self.script("implement-2.sh", "echo 'REST = 1' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (0, "merged"), r)
        self.assertIn("PART = 1", (self.repo / "calc.py").read_text())  # round 1's work was kept
        self.assertIn("REST = 1", (self.repo / "calc.py").read_text())
        prompt2 = (self.fake / "prompt-implement-2.txt").read_text()
        self.assertIn("THE SPEC WAS AMENDED (revision 2) to answer the consult stop", prompt2)
        self.assertIn("Negative divisors.", prompt2)
        architect = (self.fake / "codex-prompt-1.txt").read_text()
        self.assertIn("missing-info", architect)
        self.assertEqual(self.calls("contract"), 2)  # the amended spec passed the contract review again
        self.assertEqual(self.task_state(r)["rounds"][1]["revision"], 2)

    def test_a_too_big_consult_still_stops_for_a_split(self):
        self.script("implement-1.result.json", self.result_json("CONSULT " + json.dumps(
            {"kind": "too-big", "evidence": "two modules", "proposal": "split"})))
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"], r["stop_reason"]), (4, "escalated", "consult"), r)
        self.assertFalse((self.fake / "codex-prompt-1.txt").exists())  # the architect was not asked

    def test_an_intent_redesign_is_answered_and_the_new_revision_gets_its_own_intent_review(self):
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        self.script("intent-1.json", json.dumps({"verdict": "redesign", "reasons": [
            {"kind": "off_purpose", "detail": "handles negative divisors nobody asked for", "evidence": "calc.py:3"}]}))
        self.amend(1)
        self.script("implement-2.sh", "echo 'y = 1' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (0, "merged"), r)
        self.assertEqual(self.calls("intent"), 2)

    def test_a_spec_conflict_is_answered_and_the_next_review_starts_fresh(self):
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        self.script("review-1.json", json.dumps({"verdict": "request_changes", "findings": [
            {**FAIL_REVIEW["findings"][0], "basis": "spec-conflict", "summary": "A versus not A"}]}))
        self.amend(1)
        self.script("implement-2.sh", "echo 'y = 1' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (0, "merged"), r)
        self.assertNotIn("FOLLOW-UP REVIEW", (self.fake / "prompt-review-2.txt").read_text())

    def test_over_the_budget_the_consult_is_not_answered(self):
        Path(self.env["AGENTKIT_CONFIG"]).write_text(json.dumps({"task_token_budget": 1000}))
        self.script("implement-1.result.json", json.dumps({
            "type": "result", "is_error": False, "session_id": "s", "usage": {"input_tokens": 900, "output_tokens": 200},
            "result": "CONSULT " + json.dumps({"kind": "missing-info", "evidence": "e", "proposal": "p"})}))
        self.amend(1)
        rc, r = self.run_task()
        self.assertEqual((r["status"], r["stop_reason"]), ("escalated", "consult"), r)  # the consult is shown
        self.assertFalse((self.fake / "codex-prompt-1.txt").exists())  # but nothing more is spent on it
        self.assertEqual(self.calls("implement"), 1)

    def test_the_record_shows_the_intent_verdict_on_the_current_revision(self):
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        self.script("intent-1.json", json.dumps({"verdict": "redesign", "reasons": [
            {"kind": "off_purpose", "detail": "OLD-VERDICT", "evidence": "calc.py:3"}]}))
        self.amend(1)
        self.script("implement-2.sh", "echo 'y = 1' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual(r["status"], "merged", r)
        record = Path(r["record"]).read_text()
        self.assertIn("Intent review: proceed", record)
        self.assertNotIn("OLD-VERDICT", record)

    def test_contract_logs_of_every_loop_are_kept(self):
        self.script("implement-1.result.json", self.result_json("CONSULT " + json.dumps(
            {"kind": "missing-info", "evidence": "e", "proposal": "p"})))
        self.amend(1)
        self.script("implement-2.sh", "echo 'y = 1' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual(r["status"], "merged", r)
        logs = sorted(f.name for f in (Path(r["state"]).parent / "logs").glob("contract*.txt"))
        self.assertEqual(logs, ["contract-2.txt", "contract.txt"])

    def test_a_resume_after_a_redesign_does_not_reuse_verdicts_on_the_old_revision(self):
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        self.script("review-1.json", json.dumps({"verdict": "request_changes", "findings": [
            {**FAIL_REVIEW["findings"][0], "basis": "spec-conflict", "summary": "OLD-CONFLICT"}]}))
        self.amend(1)
        self.script("implement-2.result.json", self.result_json("CONSULT " + json.dumps(
            {"kind": "too-big", "evidence": "e", "proposal": "split"})))
        rc, first = self.run_task()
        self.assertEqual(first["stop_reason"], "consult", first)
        self.assertEqual(self.calls("intent"), 1)
        p = subprocess.run([str(AGENT_TASK), "resume", first["task"]], capture_output=True, text=True, env=self.env)
        second = json.loads(p.stdout[p.stdout.index("{\n"):])
        self.assertEqual(second["status"], "merged", second)
        self.assertEqual(self.calls("intent"), 2)  # revision 2 had no intent verdict yet: judged now
        last = sorted(self.fake.glob("prompt-review-*.txt"))[-1].read_text()
        self.assertNotIn("OLD-CONFLICT", last)

    def test_without_a_usable_amendment_the_stop_keeps_its_reason_and_message(self):
        self.script("implement-1.result.json", self.result_json("CONSULT " + json.dumps(
            {"kind": "spec-conflict", "evidence": "A and not A", "proposal": "drop A"})))
        rc, r = self.run_task()  # the fake architect's default amendment is invalid
        self.assertEqual((r["status"], r["stop_reason"]), ("escalated", "consult"), r)
        self.assertIn("spec-conflict: drop A", r["message"])
        self.assertIn("amendment was refused", r["message"])


LIMIT = json.dumps({"type": "result", "is_error": True, "result": "You've hit your usage limit. Try again at 2:12 PM."})


class ModelOutOfServiceTest(RepoFixture):
    """Roadmap lifecycle/S5: a model at its usage limit (or otherwise out of service) gives its role to another
    eligible model inside the task; a rate-limited model rests until it is back, for later tasks too."""

    def test_a_reviewer_at_its_usage_limit_is_replaced_and_the_task_merges(self):
        Path(self.env["AGEHA_MODELS_OVERLAY"]).write_text(json.dumps(
            {"roles": {"implement": "agy", "review": "codex"}}))
        self.script("agy-review-1.sh", "echo 'def div(a, b): return a / b' >> calc.py\n")
        self.script("codex-limit", "")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (0, "merged"), r)
        st = self.task_state(r)
        self.assertNotEqual(st["team"]["reviewer"], "codex")
        self.assertIn("codex", st["context"]["unavailable"])
        resting = json.loads((self.state / "resting.json").read_text())
        self.assertIn("codex", resting)
        con = sqlite3.connect(self.state / "events.db")
        kinds = [k for (k,) in con.execute("SELECT payload FROM events WHERE type = 'model_unavailable'")]
        self.assertTrue(kinds and '"rate_limited"' in kinds[0], kinds)

    def test_a_resting_model_is_left_out_of_the_next_task(self):
        self.env["AGENTKIT_EXTRA_REVIEW_WHEN"] = "always"  # not asked as an extra reviewer either
        self.env.pop("AGENTKIT_REVIEWERS", None)
        (self.state).mkdir(parents=True, exist_ok=True)
        (self.state / "resting.json").write_text(json.dumps({"codex": time.time() + 3600}))
        Path(self.env["AGEHA_MODELS_OVERLAY"]).write_text(json.dumps(
            {"roles": {"implement": "agy", "review": "codex"}}))
        self.script("agy-review-1.sh", "echo 'x = 1' >> calc.py\n")
        rc, r = self.run_task()
        st = self.task_state(r)
        self.assertNotEqual(st["team"]["reviewer"], "codex")
        self.assertFalse((self.fake / "codex-prompt-1.txt").exists())  # never asked, as primary or extra
        # a second opinion that could not be asked is not dropped: the change waits for the person
        self.assertEqual(r["status"], "needs_human", r)
        self.assertIn("codex", st["rounds"][0]["review"]["unavailable"])

    def test_a_configured_extra_reviewer_that_rests_sends_the_change_to_a_human_not_to_an_error(self):
        self.env["AGENTKIT_EXTRA_REVIEW_WHEN"] = "always"
        self.env["AGENTKIT_REVIEWERS"] = "codex"
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "resting.json").write_text(json.dumps({"codex": time.time() + 3600}))
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (3, "needs_human"), r)
        self.assertEqual(self.calls("codex"), 0)
        self.assertIn("codex", self.task_state(r)["rounds"][0]["review"]["unavailable"])

    def test_a_model_not_logged_in_is_replaced_but_does_not_rest(self):
        Path(self.env["AGEHA_MODELS_OVERLAY"]).write_text(json.dumps(
            {"roles": {"implement": "agy", "review": "codex"}}))
        self.script("agy-review-1.sh", "echo 'x = 1' >> calc.py\n")
        self.script("codex-fail", "")  # not logged in: unavailable for this task, but it does not rest
        rc, r = self.run_task()
        self.assertEqual(r["status"], "merged", r)
        self.assertIn("codex", self.task_state(r)["context"]["unavailable"])
        self.assertFalse((self.state / "resting.json").exists())

    def test_a_task_error_is_not_a_model_out_of_service(self):
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        self.script("review-1.result.json", json.dumps({"type": "result", "is_error": True, "result": "boom"}))
        rc, r = self.run_task()
        self.assertNotEqual(r["status"], "merged", r)
        self.assertNotIn("unavailable", self.task_state(r)["context"])
        self.assertEqual(self.calls("codex") + self.calls("agy"), 0)

    def test_an_implementer_taking_over_mid_task_gets_the_whole_brief_and_no_foreign_session(self):
        self.script("implement-1.sh", "echo 'def div(a, b): return a / b' >> calc.py\n")
        self.script("review-1.json", json.dumps(FAIL_REVIEW))
        self.script("implement-2.result.json", LIMIT)
        self.script("implement-3.sh", "echo '# handles zero' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual(r["status"], "merged", r)
        st = self.task_state(r)
        self.assertNotIn(st["team"]["implementer"], st["context"]["unavailable"])
        self.assertIn("--resume", json.loads((self.fake / "argv-implement-2.json").read_text()))  # its own session
        prompt = (self.fake / "prompt-implement-3.txt").read_text()  # the model that took over
        self.assertIn("Add div(a, b).", prompt)  # the spec, not only the feedback
        self.assertIn("b=0 unhandled", prompt)
        self.assertNotIn("--resume", json.loads((self.fake / "argv-implement-3.json").read_text()))

    def test_extra_reviewers_never_repeat_the_re_cast_reviewer_or_ask_a_resting_model(self):
        self.env["AGENTKIT_EXTRA_REVIEW_WHEN"] = "always"
        self.env.pop("AGENTKIT_REVIEWERS", None)
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        self.script("review-1.result.json", LIMIT)
        rc, r = self.run_task()
        review = self.task_state(r)["rounds"][0]["review"]
        self.assertEqual(len(review["reviewers"]), len(set(review["reviewers"])), review["reviewers"])
        self.assertNotIn("claude", review["reviewers"])  # resting now: not asked again as an extra reviewer
        self.assertEqual(self.calls("codex"), 1)
        # the extra reviewer that took the primary review leaves its second opinion missing: a human decides
        self.assertEqual(r["status"], "needs_human", r)
        self.assertTrue(review.get("unavailable"), review)


class EnvironmentRepairTest(RepoFixture):
    """Roadmap lifecycle/S5: a verification that fails for a missing dependency runs the repository's own setup
    once, and verification runs again, without spending a round."""

    def setUp(self):
        super().setUp()
        (self.repo / "Makefile").write_text(
            "verify:\n\t@test -e .deps || (echo \"ModuleNotFoundError: No module named 'dep'\"; exit 1)\n"
            "setup:\n\t@touch .deps\n")
        (self.repo / ".gitignore").write_text(".deps\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "deps")

    def test_a_missing_dependency_is_set_up_and_verification_passes_in_the_same_round(self):
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"], r["rounds"]), (0, "merged", 1), r)
        self.assertEqual(self.calls("implement"), 1)
        con = sqlite3.connect(self.state / "events.db")
        self.assertEqual(con.execute("SELECT count(*) FROM events WHERE type = 'environment_repaired'").fetchone()[0], 1)

    def test_a_code_failure_is_not_repaired(self):
        (self.repo / "Makefile").write_text("verify:\n\t@! grep -q 'x = 1' calc.py\nsetup:\n\t@touch SETUP_RAN\n")
        self.git("commit", "-qam", "plain")
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        self.script("implement-2.sh", "sed -i 's/x = 1/x = 2/' calc.py\n")
        rc, r = self.run_task()
        self.assertEqual(r["status"], "merged", r)
        con = sqlite3.connect(self.state / "events.db")
        self.assertEqual(con.execute("SELECT count(*) FROM events WHERE type = 'environment_repaired'").fetchone()[0], 0)


class RestingTest(unittest.TestCase):
    def test_a_re_cast_implementer_without_a_session_of_its_own_gets_the_whole_brief(self):
        from types import SimpleNamespace as NS
        from agentkit import runtimes, task as taskmod
        resuming = next(iter(runtimes.RESUMES))
        cast = NS(implementer=NS(runtime=resuming))
        self.assertTrue(taskmod._resumable(NS(implementer_session="s1"), cast))
        self.assertFalse(taskmod._resumable(NS(implementer_session=None), cast))  # just re-cast: no session yet
        self.assertFalse(taskmod._resumable(NS(implementer_session="s1"), NS(implementer=NS(runtime="none"))))

    def test_back_at_reads_the_cli_s_time_or_rests_a_while(self):
        from agentkit import task as taskmod
        now = time.mktime((2026, 12, 11, 11, 42, 0, 0, 0, -1))
        self.assertEqual(time.localtime(taskmod._back_at("try again at 2:12 PM.", now))[3:5], (14, 12))
        self.assertGreater(taskmod._back_at("try again at 9:11 AM", now), now)  # tomorrow
        self.assertEqual(taskmod._back_at("Individual quota reached. Resets in 2h28m51s.", now), now + 8931)
        self.assertEqual(taskmod._back_at("resets in 45m", now), now + 2700)
        self.assertEqual(taskmod._back_at("rate limited", now), now + taskmod.tunables.value("rest_s"))

    def test_limit_words(self):
        from agentkit import runtimes
        for text in ("You've hit your usage limit.", "429 Too Many Requests", "RESOURCE_EXHAUSTED (code 429)", "rate_limit_error", "quota exceeded",
                     "Overloaded"):
            self.assertTrue(runtimes.limited(text), text)
        for text in ("not logged in", "exited 1", ""):
            self.assertFalse(runtimes.limited(text), text)

    def test_codex_detail_names_the_cause_not_the_warning(self):
        from agentkit import runtimes
        out = json.dumps({"type": "turn.failed", "error": {"message": "You've hit your usage limit."}})
        self.assertIn("usage limit", runtimes._codex_error_detail(out, "WARNING: approvals\n"))


class ContractNormalizationTest(unittest.TestCase):
    """normalize_contract (pure function): only a named defect in an acceptance criterion blocks."""

    def test_advice_only_agrees_with_advice_listed(self):
        r = normalize_contract({"agree": True, "issues": [
            {"kind": "advice", "criterion": "AC1", "detail": "consider negative inputs"}]})
        self.assertEqual(r, {"agree": True, "issues": [], "advice": ["advice: AC1: consider negative inputs"],
                             "findings": []})

    def test_untestable_with_criterion_blocks(self):
        r = normalize_contract({"agree": True, "issues": [
            {"kind": "untestable", "criterion": "AC1", "detail": "no command verifies it"}]})
        self.assertEqual(r["agree"], False)
        self.assertEqual(r["issues"], ["untestable: AC1: no command verifies it"])
        self.assertEqual(r["advice"], [])

    def test_untestable_with_whitespace_criterion_moves_to_advice(self):
        r = normalize_contract({"agree": False, "issues": [
            {"kind": "untestable", "criterion": "  \n", "detail": "unnamed"}]})
        self.assertEqual(r["agree"], True)
        self.assertEqual(r["issues"], [])
        self.assertEqual(r["advice"], ["untestable: : unnamed"])

    def test_unknown_kind_with_criterion_blocks(self):
        r = normalize_contract({"agree": True, "issues": [
            {"kind": "style", "criterion": "AC2", "detail": "detail"}]})
        self.assertEqual(r["agree"], False)
        self.assertEqual(r["issues"], ["style: AC2: detail"])

    def test_legacy_string_issue_blocks(self):
        r = normalize_contract({"agree": True, "issues": ["no acceptance criteria"]})
        self.assertEqual(r, {"agree": False, "issues": ["no acceptance criteria"], "advice": [], "findings": [
            {"kind": "legacy", "criterion": "", "quote": "", "detail": "no acceptance criteria"}]})

    def test_null_field_renders_as_none_and_blocks(self):
        # a present key with a null value is read with str(x).strip() -> "None" (spec-literal)
        r = normalize_contract({"agree": False, "issues": [
            {"kind": "untestable", "criterion": None, "detail": None}]})
        self.assertEqual(r["agree"], False)
        self.assertEqual(r["issues"], ["untestable: None: None"])
        self.assertEqual(r["advice"], [])

    def test_absent_fields_render_as_empty_strings(self):
        r = normalize_contract({"agree": True, "issues": [{"kind": "advice"}]})
        self.assertEqual(r, {"agree": True, "issues": [], "advice": ["advice: : "], "findings": []})

    def test_absent_issues_agrees(self):
        self.assertEqual(normalize_contract({"agree": False}),
                         {"agree": True, "issues": [], "advice": [], "findings": []})

    def test_model_agree_false_with_only_advice_agrees(self):
        r = normalize_contract({"agree": False, "issues": [
            {"kind": "advice", "criterion": "AC3", "detail": "wording"}]})
        self.assertEqual(r["agree"], True)
        self.assertEqual(r["issues"], [])
        self.assertEqual(r["advice"], ["advice: AC3: wording"])

    def test_non_list_issues_and_other_item_types_are_ignored(self):
        for result in ({"agree": True, "issues": "nope"}, {"agree": True, "issues": [42, None, ["x"]]}):
            self.assertEqual(normalize_contract(result), {"agree": True, "issues": [], "advice": [], "findings": []})

    def test_a_blocking_issue_must_quote_the_spec_when_the_spec_is_given(self):
        spec = "Add div(a, b) for integers."
        quoted = {"kind": "untestable", "criterion": "AC1", "quote": "Add  div(a, b)", "detail": "d"}
        invented = {"kind": "untestable", "criterion": "AC1", "quote": "div handles floats", "detail": "e"}
        r = normalize_contract({"issues": [quoted, invented]}, spec_text=spec)
        self.assertEqual(r["issues"], ["untestable: AC1: d"])
        self.assertEqual(r["advice"], ["untestable: AC1: e"])
        self.assertEqual(r["findings"][0]["quote"], "Add  div(a, b)")

    def test_a_follow_up_blocks_only_on_text_the_amendment_added(self):
        spec = "Add div(a, b) for integers.\nDivision by zero raises ValueError."
        old = {"kind": "untestable", "criterion": "AC1", "quote": "Add div(a, b) for integers", "detail": "old"}
        new = {"kind": "contradictory", "criterion": "AC2", "quote": "Division by zero raises ValueError",
               "detail": "new"}
        r = normalize_contract({"issues": [old, new]}, spec_text=spec,
                               added="Division by zero raises ValueError.")
        self.assertEqual(r["issues"], ["contradictory: AC2: new"])
        self.assertEqual(r["advice"], ["untestable: AC1: old"])

    def test_the_architect_is_told_not_to_write_personal_ids_even_as_examples(self):
        from agentkit.agents import ARCHITECT_PROMPT
        self.assertIn("not even as an example", ARCHITECT_PROMPT)
        ARCHITECT_PROMPT.format(brief="", issues="", spec="x {y}")  # no stray braces

    def test_contract_prompt_formats_spec_with_braces(self):
        CONTRACT_PROMPT.format(brief="", spec="x {y}")  # must not raise: the template has no stray braces


class ExtraReviewersTest(RepoFixture):
    def setUp(self):
        super().setUp()
        self.env["AGENTKIT_REVIEWERS"] = "codex,agy"
        self.env["AGENTKIT_EXTRA_REVIEW_WHEN"] = "always"  # these tests exercise the extras, not the risk gate
        self.script("implement-1.sh", "printf 'def div(a, b):\\n    return a // b\\n' >> calc.py\n")

    def test_all_approve_merges_and_names_every_reviewer(self):
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (0, "merged"), r)
        self.assertIn("reviewed by claude, codex, agy", self.git("log", "-1", "--format=%B"))
        for v in ("codex", "agy"):
            self.assertIn("title: Add div", (self.fake / f"{v}-prompt-1.txt").read_text())

    def test_extra_reviewers_run_in_their_own_worktree(self):
        self.script("codex-review-1.sh", "echo junk > calc.py\n")  # a misbehaving reviewer edits files
        rc, r = self.run_task()
        self.assertEqual(r["status"], "merged", r)
        self.assertIn("def div", (self.repo / "calc.py").read_text())
        cwd = (self.fake / "codex-cwd-1").read_text()
        self.assertNotIn("/worktrees/", cwd.replace(str(self.state), ""))
        self.assertFalse(Path(cwd).exists())  # temporary worktree removed
        self.assertEqual(self.git("worktree", "list").count("\n"), 0)

    def test_blocking_finding_from_codex_sends_it_back_to_implement(self):
        self.script("codex-review-1.json", json.dumps(FAIL_REVIEW))
        self.script("implement-2.sh", "echo '# handled' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"], r["rounds"]), (0, "merged", 2), r)
        feedback = (self.fake / "prompt-implement-2.txt").read_text()
        self.assertIn("blocking/missing-edge-case/codex", feedback)

    def test_out_of_spec_blocking_finding_is_downgraded_and_does_not_block(self):
        self.script("codex-review-1.json", json.dumps({"verdict": "request_changes", "findings": [
            {"severity": "blocking", "basis": "out-of-spec", "category": "missing-edge-case",
             "summary": "leading zeros", "evidence": "x"}]}))
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"], r["rounds"]), (0, "merged", 1), r)

    def test_in_spec_blocking_finding_still_blocks(self):
        self.script("codex-review-1.json", json.dumps({"verdict": "approve", "findings": [
            {"severity": "blocking", "basis": "acceptance-criterion", "category": "spec-mismatch",
             "reproduction": "python3 -c 'import calc; print(calc.div(7, 2))' -> 3, expected 3.5",
             "summary": "div(1,0)", "evidence": "x"}]}))
        rc, r = self.run_task()
        self.assertEqual(r["rounds"], 2, r)

    def test_request_changes_from_agy_without_findings_still_blocks(self):
        self.script("agy-review-1.json", json.dumps({"verdict": "request_changes", "findings": []}))
        rc, r = self.run_task()
        self.assertEqual(r["rounds"], 2, r)

    def test_unavailable_reviewer_routes_to_human_not_merge(self):
        self.script("agy-fail", "")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (3, "needs_human"), r)
        self.assertTrue(any("agy could not review" in x for x in r["human_reasons"]), r)
        self.assertNotIn("def div", (self.repo / "calc.py").read_text())

    def test_malformed_review_counts_as_unavailable(self):
        self.script("codex-review-1.json", json.dumps({"verdict": "lgtm"}))
        rc, r = self.run_task()
        self.assertEqual(r["status"], "needs_human", r)
        self.assertTrue(any("codex" in x and "schema" in x for x in r["human_reasons"]), r)

    def test_codex_runs_sandboxed_and_ephemeral_with_strict_schema(self):
        self.run_task()
        argv = json.loads((self.fake / "codex-argv-1.json").read_text())
        self.assertEqual(argv[:2], ["exec", "--ephemeral"])
        self.assertEqual(argv[argv.index("-s") + 1], "workspace-write")
        self.assertEqual(argv[-1], "-")

    def test_unknown_reviewer_is_an_error(self):
        self.env["AGENTKIT_REVIEWERS"] = "gpt9"
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (1, "error"))


class RiskGatedReviewersTest(RepoFixture):
    """codex/agy as extra reviewers, gated on risk (default extra_review_when=risky)."""

    def setUp(self):
        super().setUp()
        self.env["AGENTKIT_REVIEWERS"] = "codex,agy"
        self.script("implement-1.sh", "printf 'def div(a, b):\\n    return a // b\\n' >> calc.py\n")

    def test_small_change_merges_on_claude_alone(self):
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (0, "merged"), r)
        self.assertFalse((self.fake / "count-codex").exists())
        self.assertFalse((self.fake / "count-agy").exists())
        self.assertEqual(self.task_state(r)["rounds"][0]["extra_review"], {"ran": False, "reasons": []})

    def test_large_diff_runs_both_extras_and_records_the_line_count(self):
        self.script("implement-1.sh", "seq 1 250 | sed 's/^/x = /' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (0, "merged"), r)
        self.assertEqual((self.calls("codex"), self.calls("agy")), (1, 1))
        rnd = self.task_state(r)["rounds"][0]
        self.assertTrue(rnd["extra_review"]["ran"], rnd)
        self.assertTrue(any("250" in x for x in rnd["extra_review"]["reasons"]), rnd)

    def test_new_sensitive_file_runs_both_extras_and_names_the_path(self):
        self.spec.write_text("---\ntitle: Add auth utils\nallowed_paths:\n  - calc.py\n  - auth_utils.py\n---\n\n"
                             "Add auth_utils.py.\n")
        self.script("implement-1.sh", "printf 'def check_token(t):\\n    return t == \"ok\"\\n' > auth_utils.py\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (0, "merged"), r)
        self.assertEqual((self.calls("codex"), self.calls("agy")), (1, 1))
        rnd = self.task_state(r)["rounds"][0]
        self.assertTrue(any("auth_utils.py" in x for x in rnd["extra_review"]["reasons"]), rnd)

    def test_sticky_after_a_large_blocking_round(self):
        self.script("implement-1.sh", "printf 'def div(a, b):\\n    return a // b\\n' >> calc.py; "
                                 "seq 1 250 | sed 's/^/x = /' >> calc.py\n")
        self.script("codex-review-1.json", json.dumps(FAIL_REVIEW))
        self.script("implement-2.sh", "head -10 calc.py > calc.tmp && mv calc.tmp calc.py\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"], r["rounds"]), (0, "merged", 2), r)
        self.assertEqual((self.calls("codex"), self.calls("agy")), (2, 2))
        rounds = self.task_state(r)["rounds"]
        self.assertTrue(any("diff size" in x for x in rounds[0]["extra_review"]["reasons"]), rounds[0])
        self.assertEqual(rounds[1]["extra_review"], {"ran": True, "reasons": ["ran in an earlier round"]})

    def test_bogus_review_when_is_an_error(self):
        self.env["AGENTKIT_EXTRA_REVIEW_WHEN"] = "bogus"
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (1, "error"), r)
        self.assertIn("extra_review_when", r["message"])

    def test_bogus_review_when_is_an_error_even_with_no_extras(self):
        self.env["AGENTKIT_REVIEWERS"] = ""
        self.env["AGENTKIT_EXTRA_REVIEW_WHEN"] = "bogus"
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (1, "error"), r)
        self.assertIn("extra_review_when", r["message"])

    def test_malformed_config_file_is_an_error(self):
        # the settings are read before any model runs, even when AGENTKIT_REVIEWERS is set
        (Path(self.tmp.name) / "agentkit.json").write_text("{ not json")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (1, "error"), r)
        self.assertIn(f"cannot read task_token_budget from {Path(self.tmp.name) / 'agentkit.json'}", r["message"])
        self.assertEqual(self.calls("implement"), 0)


class ReviewWhenPrecedenceTest(RepoFixture):
    """AGENTKIT_CONFIG file vs AGENTKIT_EXTRA_REVIEW_WHEN env."""

    def setUp(self):
        super().setUp()
        (Path(self.tmp.name) / "agentkit.json").write_text(
            json.dumps({"extra_reviewers": ["codex", "agy"], "extra_review_when": "always"}))
        del self.env["AGENTKIT_REVIEWERS"]  # so the config file's list applies
        self.script("implement-1.sh", "printf 'def div(a, b):\\n    return a // b\\n' >> calc.py\n")

    def test_config_file_always_runs_the_extras(self):
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (0, "merged"), r)
        self.assertEqual((self.calls("codex"), self.calls("agy")), (1, 1))
        self.assertTrue(self.task_state(r)["rounds"][0]["extra_review"]["ran"])

    def test_env_overrides_the_config_file(self):
        self.env["AGENTKIT_EXTRA_REVIEW_WHEN"] = "risky"
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (0, "merged"), r)
        self.assertEqual((self.calls("codex"), self.calls("agy")), (0, 0))
        self.assertEqual(self.task_state(r)["rounds"][0]["extra_review"], {"ran": False, "reasons": []})


class ClaudeReviewNormalizationTest(RepoFixture):
    def test_claude_out_of_spec_blocking_is_downgraded_too(self):
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        self.script("review-1.json", json.dumps({"verdict": "request_changes", "findings": [
            {"severity": "blocking", "basis": "out-of-spec", "category": "style", "summary": "s", "evidence": "e"}]}))
        rc, r = self.run_task()
        self.assertEqual((r["status"], r["rounds"]), ("merged", 1), r)

    def test_review_prompt_and_schema_require_basis(self):
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        self.run_task()
        argv = json.loads((self.fake / "argv-review-1.json").read_text())
        schema = json.loads(argv[argv.index("--json-schema") + 1])
        self.assertIn("basis", schema["properties"]["findings"]["items"]["required"])
        self.assertIn("out-of-spec", (self.fake / "prompt-review-1.txt").read_text())


class OtlpSink:
    """A local OTLP/HTTP endpoint that records every request (path, headers, JSON body)."""

    def __init__(self, status=200):
        import http.server
        import threading
        sink = self
        self.requests = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                sink.requests.append((self.path, dict(self.headers), json.loads(body)))
                self.send_response(status)
                self.end_headers()

            def log_message(self, *a):
                pass

        self.server = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def spans(self):
        return [sp for _, _, b in self.requests for rs in b["resourceSpans"] for ss in rs["scopeSpans"] for sp in ss["spans"]]

    def close(self):
        self.server.shutdown()


def attrs(span):
    return {a["key"]: next(iter(a["value"].values())) for a in span["attributes"]}


class TracingTest(RepoFixture):
    def setUp(self):
        super().setUp()
        self.sink = OtlpSink()
        env_file = Path(self.tmp.name) / "langfuse.env"
        env_file.write_text(f"LANGFUSE_HOST={self.sink.url}\nLANGFUSE_PUBLIC_KEY=pk-test\nLANGFUSE_SECRET_KEY=sk-test\n")
        self.env["AGENTTRACE_ENV_FILE"] = str(env_file)
        self.script("implement-1.sh", "printf 'def div(a, b):\\n    return a // b\\n' >> calc.py\n")

    def tearDown(self):
        self.sink.close()
        super().tearDown()

    def test_one_trace_per_task_with_phase_spans(self):
        rc, r = self.run_task()
        self.assertEqual(r["status"], "merged", r)
        path, headers, _ = self.sink.requests[0]
        self.assertEqual(path, "/api/public/otel/v1/traces")
        self.assertTrue(headers["Authorization"].startswith("Basic "))
        spans = self.sink.spans()
        self.assertEqual(len({s["traceId"] for s in spans}), 1)
        root = [s for s in spans if "parentSpanId" not in s]
        self.assertEqual(len(root), 1)
        ra = attrs(root[0])
        self.assertEqual(ra["langfuse.session.id"], r["task"])
        self.assertIn('"status": "merged"', ra["langfuse.observation.output"])
        names = {s["name"] for s in spans}
        self.assertTrue({"agent-task run", "contract review", "round 1: implement", "round 1: verify",
                         "round 1: review (claude)"} <= names, names)
        for s in spans:
            self.assertGreaterEqual(int(s["endTimeUnixNano"]), int(s["startTimeUnixNano"]))

    def test_child_agents_get_traceparent_of_their_phase_span(self):
        self.run_task()
        by_name = {s["name"]: s for s in self.sink.spans()}
        tp = (self.fake / "traceparent-implement-1").read_text()
        impl = by_name["round 1: implement"]
        self.assertEqual(tp, f"00-{impl['traceId']}-{impl['spanId']}-01")
        rv = by_name["round 1: review (claude)"]
        self.assertEqual((self.fake / "traceparent-review-1").read_text(), f"00-{rv['traceId']}-{rv['spanId']}-01")

    def test_unreachable_langfuse_does_not_affect_the_task(self):
        self.sink.close()
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (0, "merged"), r)

    def test_rejected_export_does_not_affect_the_task(self):
        self.sink.close()
        self.sink = OtlpSink(status=401)
        (Path(self.env["AGENTTRACE_ENV_FILE"])).write_text(
            f"LANGFUSE_HOST={self.sink.url}\nLANGFUSE_PUBLIC_KEY=x\nLANGFUSE_SECRET_KEY=y\n")
        rc, r = self.run_task()
        self.assertEqual(r["status"], "merged", r)

    def test_no_keys_means_no_export_and_no_traceparent(self):
        self.env["AGENTTRACE_ENV_FILE"] = "/dev/null"
        self.run_task()
        self.assertEqual(self.sink.requests, [])
        self.assertEqual((self.fake / "traceparent-implement-1").read_text(), "")


class GithubModeTest(RepoFixture):
    """GitHub flow against a local bare 'origin' and a fake gh."""

    def setUp(self):
        super().setUp()
        self.origin = Path(self.tmp.name) / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True, env=self.env)
        self.git("remote", "add", "origin", str(self.origin))
        self.git("push", "-q", "origin", "main")
        ghdir = Path(self.tmp.name) / "ghbin"
        ghdir.mkdir()
        (ghdir / "gh").symlink_to(HERE / "fake_gh.sh")
        self.env["PATH"] = f"{ghdir}:{self.env['PATH']}"

    def run_gh(self, checks="pass"):
        self.env["FAKE_GH_CHECKS"] = checks
        p = subprocess.run([str(AGENT_TASK), "run", "-C", str(self.repo), "--mode", "remote", str(self.spec)],
                           capture_output=True, text=True, env=self.env)
        return p.returncode, json.loads(p.stdout[p.stdout.index("{\n"):])

    def origin_main(self):
        return self.git("log", "-1", "--format=%B", "main", cwd=self.origin)

    def gh_log(self):
        return (self.fake / "gh.log").read_text()

    def test_github_pr_ci_pass_merges(self):
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        rc, r = self.run_gh("pass")
        self.assertEqual((rc, r["status"]), (0, "merged"), r)
        self.assertIn("Agent-Task:", self.origin_main())
        self.assertIn("--match-head-commit", self.gh_log())

    def test_github_no_ci_still_merges_on_local_verify(self):
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        rc, r = self.run_gh("none")
        self.assertEqual(r["status"], "merged", r)

    def test_github_ci_failure_blocks(self):
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        rc, r = self.run_gh("fail")
        self.assertEqual(r["status"], "needs_human", r)
        self.assertIn("CI failed", r["message"])
        self.assertNotIn("pr merge", self.gh_log())

    def test_github_policy_leaves_pr_open(self):
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py; printf 'verify:\\n\\ttrue\\n' > Makefile\n")
        rc, r = self.run_gh("pass")
        self.assertEqual(r["status"], "needs_human")
        self.assertEqual(r["pr"], "https://github.com/o/r/pull/1")
        self.assertNotIn("pr merge", self.gh_log())
        self.assertIn("Needs human review", self.gh_log())

    def gh_log_or_empty(self):
        f = self.fake / "gh.log"
        return f.read_text() if f.exists() else ""

    def origin_branches(self):
        return self.git("for-each-ref", "--format=%(refname)", "refs/heads", cwd=self.origin).splitlines()

    def secret_stop(self):
        """G7: an unapproved diff that adds a key stops before anything is published."""
        self.script("implement-1.sh", f"echo 'x = 1' >> calc.py; echo 'K = \"{AWS_KEY}\"' >> calc.py\n")
        self.env["FAKE_GH_CHECKS"] = "pass"
        p = subprocess.run([str(AGENT_TASK), "run", "-C", str(self.repo), "--mode", "remote", str(self.spec)],
                           capture_output=True, text=True, env=self.env)
        result = p.stdout[p.stdout.index("{\n"):]
        r = json.loads(result)
        self.assertEqual((p.returncode, r["status"]), (3, "needs_human"), r)
        self.assertEqual(r["human_reasons"], ["secret?: calc.py: aws-access-key"])
        self.assertNotIn("pr create", self.gh_log_or_empty())
        self.assertEqual(self.origin_branches(), ["refs/heads/main"])
        self.assertIn(f"ageha approve {r['task']}", r["message"])
        self.assertIn(f"ageha resume {r['task']}", r["message"])
        self.assertIn("nothing was published", r["message"])
        self.assertNotIn(AWS_KEY, result)
        gate = task_events(self.state, r["task"], "needs_human")
        self.assertTrue(gate)
        self.assertFalse(any(AWS_KEY in e for e in gate))
        return r["task"]

    def test_an_unapproved_secret_publishes_nothing(self):  # G7
        self.secret_stop()

    def test_the_persons_approval_says_it_is_not_a_secret_and_merges(self):  # G8
        tid = self.secret_stop()
        from agentkit import human, store, task
        env = {k: v for k, v in self.env.items()
               if k.startswith(("AGENTKIT_", "AGEHA_", "GIT_", "FAKE_", "AGENTTRACE_")) or k == "PATH"}
        with mock.patch.dict(os.environ, env), mock.patch.object(human, "human_terminal", return_value=True), \
                mock.patch("urllib.request.urlopen") as urlopen, redirect_stdout(io.StringIO()):
            urlopen.return_value.__enter__.return_value.status = 200  # never reaches a real Langfuse
            store.ROOT, old_root = self.state, store.ROOT
            try:
                code = task.approve(tid)
                t = store.load(tid)
            finally:
                store.ROOT = old_root
        self.assertEqual((code, t.status.value), (0, "merged"), t.message)
        self.assertIn("pr create", self.gh_log())
        self.assertIn("pr merge", self.gh_log())

    def test_a_resumed_secret_is_removed_and_merges_without_the_person(self):  # G12
        tid = self.secret_stop()
        self.script("implement-2.sh", "sed -i '/^K = /d' calc.py\n")
        self.script("review-2.json", json.dumps({"verdict": "approve", "findings": [
            {"severity": "minor", "basis": "security", "category": "security",
             "summary": f"the key {AWS_KEY} is gone from calc.py", "evidence": "calc.py", "reproduction": "",
             "guarantee": ""}]}))
        p = subprocess.run([str(AGENT_TASK), "resume", tid], capture_output=True, text=True, env=self.env)
        result = p.stdout[p.stdout.index("{\n"):]
        r = json.loads(result)
        prompt = (self.fake / "prompt-implement-2.txt").read_text()
        self.assertIn("remove the value from the change", prompt)
        self.assertIn("- calc.py: aws-access-key", prompt)
        self.assertNotIn(AWS_KEY, prompt)
        self.assertEqual(r["status"], "merged", r)
        self.assertEqual(self.calls("review"), 2)
        self.assertIn(AWS_KEY, Path(r["state"]).read_text())  # the finding quoting the key was really used
        self.assertIn("pr create", self.gh_log())
        self.assertNotIn(AWS_KEY, self.gh_log())
        self.assertNotIn(AWS_KEY, Path(r["record"]).read_text())
        self.assertNotIn(AWS_KEY, result)
        origin_calc = self.git("show", "main:calc.py", cwd=self.origin)
        self.assertIn("x = 1", origin_calc)
        self.assertNotIn(AWS_KEY, origin_calc)
        self.assertNotIn(AWS_KEY, self.origin_main())

    def test_a_key_in_the_head_lines_never_reaches_the_pushed_commit(self):  # G15
        # A proceed intent review keeps no reasons (agents.normalize_intent moves them to advice), so the key
        # reaches prrecord.head_lines, and through it the squash message and the PR body, via the spec goal.
        self.spec.write_text(SPEC + f"\n## Goal\n\nAdd div(a, b); the old key {AWS_KEY} is retired.\n")
        self.script("intent-1.json", json.dumps({"verdict": "proceed", "reasons": [
            {"kind": "scope", "detail": "fine", "evidence": f"saw {AWS_KEY}"}]}))
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        rc, r = self.run_gh("pass")
        self.assertEqual(r["status"], "merged", r)
        self.assertNotIn(AWS_KEY, self.gh_log())
        self.assertNotIn(AWS_KEY, self.origin_main())
        self.assertIn("<redacted:aws-access-key>", self.origin_main())

    def test_a_literal_in_a_file_name_is_redacted_and_nothing_is_published(self):  # G19, G20
        self.script("implement-1.sh", f"printf 'PASSWORD = \"%s\"\\n' '{NAME_LITERAL}' > {NAME_LITERAL}.py\n")
        rc, r = self.run_gh("pass")
        self.assertEqual(r["status"], "needs_human", r)
        self.assertIn("secret?: <redacted:assigned-secret>.py: assigned-secret", r["human_reasons"])
        self.assertIn("scope: <redacted:assigned-secret>.py is outside allowed_paths", r["human_reasons"])
        self.assertNotIn("pr create", self.gh_log_or_empty())
        self.assertEqual(self.origin_branches(), ["refs/heads/main"])
        self.assertNotIn(NAME_LITERAL, json.dumps(r))
        state = self.task_state(r)  # only the fields the merge gate writes (G20)
        self.assertNotIn(NAME_LITERAL, json.dumps(state["human_reasons"]) + state["message"])
        gate = task_events(self.state, r["task"], "needs_human")
        self.assertTrue(gate)
        self.assertFalse(any(NAME_LITERAL in e for e in gate))

    def test_a_push_failure_never_repeats_a_key_from_a_hook(self):  # G24
        hook = self.origin / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\nprintf 'AKIA%s\\n' QQQQQQQQQQQQQQQQ >&2\nexit 1\n")
        hook.chmod(0o755)
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        p = subprocess.run([str(AGENT_TASK), "run", "-C", str(self.repo), "--mode", "remote", str(self.spec)],
                           capture_output=True, text=True, env=self.env)
        result = p.stdout[p.stdout.index("{\n"):]
        r = json.loads(result)
        key = "AKIA" + "Q" * 16
        self.assertEqual(r["status"], "error", r)
        self.assertTrue(r["message"].startswith("GitError:"), r["message"])
        self.assertIn("<redacted:aws-access-key>", r["message"])
        self.assertNotIn(key, result)
        stopped = task_events(self.state, r["task"], "stopped")
        self.assertTrue(stopped)
        self.assertFalse(any(key in e for e in stopped))


class SquashMessageTest(unittest.TestCase):
    def test_the_squash_message_never_holds_a_key(self):  # G15
        from types import SimpleNamespace

        from agentkit import settings, task
        from agentkit.store import Task
        t = Task(id="t1", repo="/nonexistent", base="main", base_sha="0" * 40, mode="remote", title="x",
                 implementer="impl", rounds=[{"round": 1, "revision": 1, "verify_label": "make verify",
                                              "review": {"reviewers": ["rev"]},
                                              "intent": {"verdict": "proceed", "reasons": [
                                                  {"kind": "scope", "detail": "d", "evidence": f"saw {AWS_KEY}"}]}}])
        with mock.patch.object(settings, "get", return_value=""):
            msg = task._squash_message(t, SimpleNamespace(title="Add div"))
        self.assertIn("<redacted:aws-access-key>", msg)
        self.assertNotIn(AWS_KEY, msg)
        self.assertIn("Agent-Task: t1", msg)


if __name__ == "__main__":
    unittest.main()
