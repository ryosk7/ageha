"""Foundation pieces: decision function, event log, contract pins, typed stops, project brief, commit identity."""

import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from agentkit import agents, decide, reviewers  # noqa: E402
from agentkit.registry import Model  # noqa: E402
from test_task import FAIL_REVIEW, AGENT_TASK, RepoFixture, fail_review  # noqa: E402


def rnd(outcome, blocking=None):
    r = {"outcome": outcome}
    if blocking is not None:
        r["review"] = {"findings": [{"severity": "blocking"}] * blocking + [{"severity": "minor"}]}
    return r


def conflict_round(summaries=("the spec contradicts itself",), with_repro=True):
    """A round whose review holds blocking `spec-conflict` findings (as normalize_review would leave them)."""
    findings = [{"severity": "blocking", "basis": "spec-conflict", "category": "spec-conflict", "summary": s,
                 "evidence": "both sides quoted", "reproduction": "two sessions started at once" if with_repro else ""}
                for s in summaries]
    return {"outcome": "request_changes", "review": {"findings": findings}}


class DecideTest(unittest.TestCase):
    def test_approve_merges(self):
        self.assertEqual(decide.after_round([rnd("approve", 0)], 3), decide.Decision("merge", "approved"))

    def test_first_rejection_goes_to_next_round(self):
        self.assertEqual(decide.after_round([rnd("request_changes", 5)], 3).action, "next_round")

    def test_no_progress_stops(self):
        for counts in ((3, 3), (3, 4)):
            d = decide.after_round([rnd("request_changes", c) for c in counts], 3)
            self.assertEqual((d.action, d.reason), ("stop", "no_progress"), counts)

    def test_decreasing_continues(self):
        self.assertEqual(decide.after_round([rnd("request_changes", 3), rnd("request_changes", 2)], 3).action,
                         "next_round")

    def test_unreviewed_rounds_are_skipped_when_comparing(self):
        rounds = [rnd("request_changes", 2), rnd("verify failed"), rnd("request_changes", 2)]
        self.assertEqual(decide.after_round(rounds, 5).reason, "no_progress")
        self.assertEqual(decide.after_round(rounds[:2], 5), decide.Decision("next_round", "verify_failed"))

    def test_round_limit(self):
        d = decide.after_round([rnd("request_changes", 3), rnd("request_changes", 2), rnd("request_changes", 1)], 3)
        self.assertEqual((d.action, d.reason), ("stop", "max_rounds"))

    def test_code_that_returns_to_an_earlier_state_is_an_oscillation(self):
        r1, r2, r3 = rnd("request_changes", 3), rnd("request_changes", 2), rnd("request_changes", 1)
        r1["tree"], r2["tree"], r3["tree"] = "A", "B", "A"
        d = decide.after_round([r1, r2, r3], 8)
        self.assertEqual((d.action, d.reason), ("stop", "no_progress"))
        self.assertIn("round 1", d.detail)
        r3["tree"] = "C"
        self.assertEqual(decide.after_round([r1, r2, r3], 8).action, "next_round")

    def test_returning_to_an_unjudged_state_or_with_fixes_is_not_an_oscillation(self):
        r1, r2, r3 = rnd("timed out"), rnd("request_changes", 2), rnd("request_changes", 1)
        r1["tree"], r2["tree"], r3["tree"] = "A", "B", "A"  # round 1 was never judged (a timeout)
        self.assertEqual(decide.after_round([r1, r2, r3], 8).action, "next_round")
        r1["outcome"] = "request_changes"
        r1["review"] = {"findings": [{"severity": "blocking"}] * 3}
        r3["review"]["previous"] = [{"number": 1, "status": "fixed"}]  # reviewers saw a fix
        self.assertEqual(decide.after_round([r1, r2, r3], 8).action, "next_round")

    def test_the_rail_names_no_progress_when_there_was_none(self):
        r1, r2 = rnd("request_changes", 1), rnd("request_changes", 1)
        r2["review"]["previous"] = [{"number": 1, "status": "not_fixed"}]
        self.assertEqual(decide.after_round([r1, r2], 2).reason, "not_fixed")

    def test_oscillation_names_the_round_as_the_task_counts_it(self):
        r1, r2, r3 = rnd("request_changes", 3), rnd("request_changes", 2), rnd("request_changes", 1)
        for r, n, tree in ((r1, 4, "A"), (r2, 5, "B"), (r3, 6, "A")):
            r["round"], r["tree"] = n, tree
        self.assertIn("after round 4", decide.after_round([r1, r2, r3], 8).detail)

    def test_two_rounds_without_changes_stop(self):
        d = decide.after_round([rnd("no changes"), rnd("no changes")], 8)
        self.assertEqual((d.action, d.reason), ("stop", "no_progress"))
        self.assertEqual(decide.after_round([rnd("no changes")], 8).action, "next_round")

    def test_the_same_verification_failure_twice_stops_but_a_different_one_goes_on(self):
        a, b = rnd("verify failed"), rnd("verify failed")
        a["verify_failure"] = b["verify_failure"] = "print-1"
        self.assertEqual(decide.after_round([a, b], 8).reason, "no_progress")
        b["verify_failure"] = "print-2"  # same exit code, different failure: it moved on
        self.assertEqual(decide.after_round([a, b], 8).action, "next_round")

    def test_fixed_previous_finding_is_progress_even_with_a_new_one(self):
        r2 = rnd("request_changes", 1)
        r2["review"]["previous"] = [{"number": 1, "status": "fixed", "reviewer": "codex"}]
        self.assertEqual(decide.after_round([rnd("request_changes", 1), r2], 3).action, "next_round")

    def test_nothing_fixed_stops(self):
        r2 = rnd("request_changes", 1)
        r2["review"]["previous"] = [{"number": 1, "status": "not_fixed"}]
        d = decide.after_round([rnd("request_changes", 1), r2], 3)
        self.assertEqual((d.action, d.reason), ("stop", "not_fixed"))

    def test_spec_conflict_stops_in_round_1(self):
        d = decide.after_round([conflict_round()], 3)
        self.assertEqual((d.action, d.reason), ("stop", "spec_conflict"))
        self.assertTrue(d.detail.startswith("the spec contradicts itself: "))
        self.assertIn("the spec contradicts itself", d.detail)

    def test_spec_conflict_wins_over_max_rounds(self):
        rounds = [rnd("request_changes", 2), rnd("request_changes", 2), conflict_round()]
        d = decide.after_round(rounds, 3)  # the last allowed round: without the conflict this is max_rounds
        self.assertEqual((d.action, d.reason), ("stop", "spec_conflict"))

    def test_spec_conflict_with_other_blocking_findings(self):
        r = conflict_round()
        r["review"]["findings"].append({"severity": "blocking", "basis": "spec", "category": "missing-edge-case",
                                        "summary": "another problem", "evidence": "e", "reproduction": "r"})
        d = decide.after_round([r], 3)
        self.assertEqual((d.action, d.reason), ("stop", "spec_conflict"))
        self.assertNotIn("another problem", d.detail)

    def test_spec_conflict_detail_joins_the_summaries(self):
        d = decide.after_round([conflict_round(summaries=("A", "B"))], 3)
        self.assertEqual(d.detail, "the spec contradicts itself: A; B")

    def test_spec_conflict_without_a_reproduction_does_not_stop(self):
        # normalize_review downgrades a blocking spec-conflict finding that lacks a reproduction; the result
        # reaches after_round as minor, so it must not stop the task
        review = agents.normalize_review({"verdict": "request_changes",
                                          "findings": [conflict_round(with_repro=False)["review"]["findings"][0]],
                                          "previous": []})
        self.assertEqual(review["findings"][0]["severity"], "minor")
        d = decide.after_round([{"outcome": "request_changes", "review": review}], 3)
        self.assertNotEqual(d.reason, "spec_conflict")

    def test_normalize_keeps_a_blocking_spec_conflict_with_reproduction(self):
        f = conflict_round()["review"]["findings"][0]
        review = agents.normalize_review({"verdict": "request_changes", "findings": [f], "previous": []})
        self.assertEqual(review["findings"][0]["severity"], "blocking")
        self.assertEqual(review["verdict"], "request_changes")

    def test_schema_and_valid_review_accept_spec_conflict(self):
        f = conflict_round()["review"]["findings"][0]
        self.assertIn("spec-conflict", agents.FINDING["properties"]["basis"]["enum"])
        self.assertTrue(agents.valid_review({"verdict": "request_changes", "findings": [f], "previous": []}))

    def test_empty_is_an_error(self):
        with self.assertRaises(ValueError):
            decide.after_round([], 3)

    def test_assess(self):
        a = decide.assess("running", None, [], pid_alive=False)
        self.assertEqual(a.state, "stale")
        a = decide.assess("escalated", "no_progress", [rnd("request_changes", 3), rnd("request_changes", 3)], True)
        self.assertEqual((a.state, a.blocking_trend), ("no_progress", (3, 3)))
        self.assertIn("Split", a.next_step)
        self.assertEqual(decide.assess("weird", None, [], True).state, "error")
        for state in decide.NEXT_STEP_STATES:
            self.assertTrue(decide.assess(state, None, [], True).next_step)

    def test_assess_spec_conflict(self):
        a = decide.assess("escalated", "spec_conflict", [conflict_round()], True)
        self.assertEqual(a.state, "spec_conflict")
        self.assertIn("Redesign the spec", a.next_step)
        self.assertIn("ageha resume", a.next_step)


class GuaranteeTest(unittest.TestCase):
    """When the spec declares guarantees, a blocking spec-based finding must name the one it breaks."""

    def finding(self, basis="spec", guarantee=""):
        f = {"severity": "blocking", "basis": basis, "category": "missing-edge-case",
             "summary": "s", "evidence": "e", "reproduction": "repro"}
        if guarantee is not None:
            f["guarantee"] = guarantee
        return f

    def review(self, finding):
        return {"verdict": "request_changes", "findings": [finding], "previous": []}

    def test_naming_a_declared_guarantee_stays_blocking(self):
        for basis in ("spec", "acceptance-criterion"):
            with self.subTest(basis=basis):
                r = agents.normalize_review(self.review(self.finding(basis=basis, guarantee="G1")), ("G1", "G2"))
                self.assertEqual(r["findings"][0]["severity"], "blocking")
                self.assertEqual(r["verdict"], "request_changes")

    def test_naming_no_declared_guarantee_is_minor_and_approves(self):
        for basis in ("spec", "acceptance-criterion"):
            for guarantee in ("", "G7", None):
                with self.subTest(basis=basis, guarantee=guarantee):
                    r = agents.normalize_review(self.review(self.finding(basis=basis, guarantee=guarantee)),
                                                ("G1", "G2"))
                    f = r["findings"][0]
                    self.assertEqual((f["severity"], f.get("downgraded")), ("minor", "names no declared guarantee"))
                    self.assertEqual(r["verdict"], "approve")  # its only blocking finding was downgraded

    def test_regression_security_and_spec_conflict_are_never_downgraded(self):
        for basis in ("regression", "security", "spec-conflict"):
            with self.subTest(basis=basis):
                r = agents.normalize_review(self.review(self.finding(basis=basis, guarantee="")), ("G1", "G2"))
                self.assertEqual(r["findings"][0]["severity"], "blocking")
                self.assertEqual(r["verdict"], "request_changes")

    def test_a_spec_without_guarantees_is_unchanged(self):
        r = agents.normalize_review(self.review(self.finding(guarantee="")))  # guarantees=()
        self.assertEqual(r["findings"][0]["severity"], "blocking")
        self.assertEqual(r["verdict"], "request_changes")

    def test_finding_schema_requires_guarantee(self):
        self.assertIn("guarantee", agents.FINDING["required"])
        self.assertIn("guarantee", agents.FINDING["properties"])

    def test_review_prompt_without_guarantees_is_unchanged(self):
        p = agents.code_review_prompt("SPECTEXT", "base", "make test", Path("/scratch"))
        self.assertEqual(p, agents.code_review_prompt("SPECTEXT", "base", "make test", Path("/scratch"),
                                                      guarantees=()))
        self.assertNotIn("guarantee", p.lower())
        self.assertNotIn("Guarantees", p)

    def test_review_prompt_with_guarantees_carries_the_paragraph_before_the_spec(self):
        p = agents.code_review_prompt("SPECTEXT", "base", "make test", Path("/scratch"), guarantees=("G1",))
        self.assertIn("guarantee: if the spec has a `## Guarantees` section", p)
        self.assertLess(p.index("guarantee: if the spec has a"), p.index("\n\nSPEC:\n"))
        self.assertIn("SPECTEXT", p.split("SPEC:\n", 1)[1])

    def test_weak_tests_section_without_guarantees_is_unchanged(self):
        w = agents.weak_tests_section(("t1.py",))
        self.assertEqual(w, agents.weak_tests_section(("t1.py",), guarantees=()))
        self.assertNotIn("guarantee", w.lower())
        self.assertNotIn("Guarantees", w)

    def test_weak_tests_section_with_guarantees_demands_a_test_for_the_guarantee(self):
        w = agents.weak_tests_section(("t1.py",), guarantees=("G1",))
        self.assertIn("leave a declared guarantee undemonstrated", w)
        self.assertIn("behaviour-preserving (a refactor), it is expected; ignore it.", w)

    def test_review_extra_passes_guarantees_to_every_reviewer(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            env = {**os.environ, "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@e",
                   "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@e"}
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True, env=env)
            (repo / "a.txt").write_text("x\n")
            subprocess.run(["git", "add", "a.txt"], cwd=repo, check=True, env=env)
            subprocess.run(["git", "commit", "-qm", "c1"], cwd=repo, check=True, env=env)
            models = [Model(name="alpha", runtime="claude-code", family="f-alpha"),
                      Model(name="beta", runtime="claude-code", family="f-beta")]
            valid = {"verdict": "approve", "findings": [], "previous": []}
            with mock.patch.object(agents, "review_code", return_value=valid) as stub:
                out = reviewers.review_extra(models, repo, "prompt", Path(tmp) / "logs", 1, Path(tmp) / "scratch",
                                             guarantees=("G1",))
            self.assertEqual(out, {"alpha": valid, "beta": valid})
            # Counted from the recorded call list: review_extra calls the stub from several threads, and
            # Mock.call_count is bumped with an unlocked `+= 1` that can lose an update under load, while
            # each call's list.append is atomic.
            self.assertEqual(len(stub.call_args_list), 2)
            for call in stub.call_args_list:
                self.assertEqual(call.kwargs["guarantees"], ("G1",))


class InProcessState(unittest.TestCase):
    """Imports agentkit modules with AGENTKIT_STATE_DIR pointing at a temp dir."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        from agentkit import store
        self.store = store
        self._root = store.ROOT
        store.ROOT = Path(self.tmp.name) / "state"

    def tearDown(self):
        self.store.ROOT = self._root
        self.tmp.cleanup()


class PinsTest(InProcessState):
    def test_record_and_lookup(self):
        from agentkit import pins
        self.assertIsNone(pins.lookup("spec A"))
        pins.record("spec A", "t1")
        pins.record("spec A", "t2")  # never overwritten
        self.assertEqual(pins.lookup("spec A"), "t1")
        self.assertIsNone(pins.lookup("spec A."))

    def test_corrupt_store_is_empty(self):
        from agentkit import pins
        for bad in ("{bad", "[1]", '{"x": 1}'):
            pins.path().parent.mkdir(parents=True, exist_ok=True)
            pins.path().write_text(bad)
            self.assertIsNone(pins.lookup("spec"))
            pins.record("spec", "t")
            self.assertEqual(pins.lookup("spec"), "t")
            pins.path().unlink()


class EventsTest(InProcessState):
    def test_append_and_read_in_order(self):
        from agentkit import events
        events.append("a", "task_started", title="x")
        events.append("a", "verified", ok=True)
        events.append("b", "task_started")
        got = events.for_task("a")
        self.assertEqual([(e.seq, e.type) for e in got], [(1, "task_started"), (2, "verified")])
        self.assertEqual(got[1].payload, {"ok": True})
        self.assertEqual(events.task_ids(), ["a", "b"])

    def test_unknown_type_is_rejected(self):
        from agentkit import events
        with self.assertRaises(ValueError):
            events.append("a", "typo")

    def test_write_failure_does_not_raise(self):
        from agentkit import events
        self.store.ROOT.mkdir(parents=True)
        events.db_path().mkdir()  # a directory where the db should be: sqlite cannot open it
        events.append("a", "task_started")  # warns on stderr, does not raise

    def test_import_legacy_is_idempotent(self):
        from agentkit import events, store
        t = store.Task(id="old", repo="/r", base="main", base_sha="x", mode="local", title="t",
                       status=store.Status.MERGED)
        t.save()
        self.assertEqual(events.import_legacy(), 1)
        self.assertEqual(events.import_legacy(), 0)
        self.assertEqual(events.for_task("old")[0].payload["status"], "merged")

    def test_new_id_is_unique_within_a_second(self):
        a = self.store.new_id("Same title")
        self.assertTrue((self.store.ROOT / "tasks" / a).is_dir())  # reserved
        b = self.store.new_id("Same title")
        self.assertNotEqual(a, b)
        self.assertTrue(b.startswith(a))


class PipelineFoundationTest(RepoFixture):
    def events(self, task_id):
        con = sqlite3.connect(self.state / "events.db")
        return [r[0] for r in con.execute("SELECT type FROM events WHERE task_id = ? ORDER BY seq", (task_id,))]

    def test_merged_task_records_the_event_sequence(self):
        self.script("implement-1.sh", "echo '# x' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual(rc, 0, r)
        self.assertEqual([e for e in self.events(r["task"]) if e != "step"],
                         ["task_started", "context_loaded", "contract_reviewed", "implemented", "verified", "intent_reviewed", "reviewed", "decided",
                          "merged"])
        con = sqlite3.connect(self.state / "events.db")
        kinds = [json.loads(p)["kind"] for (p,) in con.execute(
            "SELECT payload FROM events WHERE task_id = ? AND type = 'step' ORDER BY seq", (r["task"],))]
        self.assertEqual(kinds, ["contract", "implement", "verify", "intent", "review", "merge"])

    def test_accepted_spec_is_not_reviewed_again(self):
        rc1, r1 = self.run_task()  # implement does nothing: no_changes, but the contract was accepted
        rc2, r2 = self.run_task()
        self.assertEqual(self.calls("contract"), 1)
        self.assertEqual(self.task_state(r2)["contract"]["pinned_by"], r1["task"])
        self.assertIn("contract_pinned", self.events(r2["task"]))
        self.spec.write_text(self.spec.read_text() + "More.\n")
        self.run_task()
        self.assertEqual(self.calls("contract"), 2)

    def test_rejected_spec_is_not_pinned(self):
        self.script("contract-1.json", json.dumps({"agree": False, "issues": ["no acceptance criteria"]}))
        self.run_task()
        self.run_task()
        self.assertEqual(self.calls("contract"), 2)

    def test_brief_from_the_base_commit_reaches_every_agent(self):
        (self.repo / "AGENTS.md").write_text("BRIEF-MARKER: keep it small.\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "brief")
        # the implementer rewrites the brief; reviewers must still see the base version
        self.script("implement-1.sh", "echo 'TAMPERED' > AGENTS.md; echo '# x' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual(rc, 3, r)  # changing the brief is not in allowed_paths: routed to a human
        for kind in ("contract", "implement", "review"):
            prompt = (self.fake / f"prompt-{kind}-1.txt").read_text()
            self.assertIn("BRIEF-MARKER", prompt, kind)
            self.assertNotIn("TAMPERED", prompt, kind)

    def test_commits_use_repo_identity_with_agent_co_author(self):
        self.git("config", "user.name", "Repo Owner")
        self.git("config", "user.email", "owner@example.com")
        for k in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
            self.env.pop(k)
        self.script("implement-1.sh", "echo '# x' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual(rc, 0, r)
        self.assertEqual(self.git("log", "-1", "--format=%an <%ae>"), "Repo Owner <owner@example.com>")
        self.assertIn("Co-authored-by: agent-task <agent-task@localhost>", self.git("log", "-1", "--format=%B"))

    def test_sigterm_stops_cleanly_and_keeps_the_work(self):
        self.script("implement-1.sh", "echo '# partial' >> calc.py; touch \"$FAKE_DIR/started\"; sleep 30\n")
        p = subprocess.Popen([str(AGENT_TASK), "run", "-C", str(self.repo), "--mode", "local", str(self.spec)],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=self.env)
        deadline = time.time() + 20
        while not (self.fake / "started").exists() and time.time() < deadline:
            time.sleep(0.1)
        p.send_signal(signal.SIGTERM)
        out, _ = p.communicate(timeout=30)
        r = json.loads(out[out.index("{\n"):])
        self.assertEqual((p.returncode, r["status"], r["stop_reason"]), (1, "error", "interrupted"), r)
        self.assertIn("# partial", Path(r["final_patch"]).read_text())
        self.assertEqual(self.events(r["task"])[-1], "stopped")

    def test_follow_up_review_is_narrowed_and_fixes_count_as_progress(self):
        for n in (1, 2, 3):
            self.script(f"implement-{n}.sh", f"echo '# try {n}' >> calc.py\n")
        self.script("review-1.json", json.dumps(fail_review(1)))
        r2 = fail_review(1)
        r2["findings"][0]["summary"] = "a new regression from the fix"
        r2["previous"] = [{"number": 1, "status": "fixed", "evidence": "rerun: ok"}]
        self.script("review-2.json", json.dumps(r2))
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"], r["rounds"]), (0, "merged", 3), r)  # not stopped at 1 -> 1
        prompt2 = (self.fake / "prompt-review-2.txt").read_text()
        self.assertIn("FOLLOW-UP REVIEW (round 2)", prompt2)
        self.assertIn("1. [claude] problem 0", prompt2)
        head1 = self.task_state(r)["rounds"][0]["head"]
        self.assertIn(f"git diff {head1}..HEAD", prompt2)
        self.assertNotIn("FOLLOW-UP", (self.fake / "prompt-review-1.txt").read_text())

    def test_resume_continues_the_saved_work_with_an_amended_spec(self):
        for n in (1, 2):
            self.script(f"implement-{n}.sh", f"echo '# try {n}' >> calc.py\n")
            self.script(f"review-{n}.json", json.dumps(fail_review(2)))
        rc, r1 = self.run_task()
        self.assertEqual(r1["stop_reason"], "no_progress")
        amended = self.spec.parent / "amended.md"
        amended.write_text(self.spec.read_text() + "Input domain: ints only.\n")
        self.script("implement-3.sh", "echo '# resumed' >> calc.py\n")
        p = subprocess.run([str(AGENT_TASK), "resume", r1["task"], "--spec", str(amended)],
                           capture_output=True, text=True, env=self.env)
        r2 = json.loads(p.stdout[p.stdout.index("{\n"):])
        self.assertEqual((p.returncode, r2["status"]), (0, "merged"), r2)
        calc = self.git("show", "main:calc.py")
        self.assertIn("# try 2", calc)   # earlier work kept
        self.assertIn("# resumed", calc)
        prompt = (self.fake / "prompt-implement-3.txt").read_text()
        self.assertIn("RESUMED TASK", prompt)
        self.assertIn("Input domain: ints only.", prompt)
        old = json.loads((self.state / "tasks" / r1["task"] / "task.json").read_text())
        self.assertEqual(old["status"], "discarded")
        self.assertIn(r2["task"], old["message"])
        self.assertEqual(self.task_state(r2)["resumed_from"], r1["task"])

    def test_resume_refuses_a_task_without_kept_work(self):
        self.script("implement-1.sh", "echo '# x' >> calc.py\n")
        rc, r = self.run_task()
        p = subprocess.run([str(AGENT_TASK), "resume", r["task"]], capture_output=True, text=True, env=self.env)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("no kept work", p.stderr)

    def test_hidden_acceptance_check_gates_and_stays_hidden(self):
        check = self.spec.parent / "accept_check.sh"  # outside the repository
        check.write_text("grep -q 'def div' calc.py || { echo 'div missing'; exit 1; }\n")
        self.spec.write_text(self.spec.read_text().replace(
            "---\n\nAdd", f"acceptance:\n  - sh {check}\n---\n\nAdd"))
        self.script("implement-1.sh", "echo '# not yet' >> calc.py\n")
        self.script("implement-2.sh", "printf 'def div(a, b):\\n    return a / b\\n' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"], r["rounds"]), (0, "merged", 2), r)
        self.assertIn("div missing", (self.fake / "prompt-implement-2.txt").read_text())
        self.assertEqual(self.calls("review"), 1)  # no review of a round that failed the hidden check
        for f in self.fake.glob("prompt-*.txt"):
            self.assertNotIn(str(check), f.read_text(), f.name)
            self.assertNotIn("acceptance:", f.read_text(), f.name)

    def test_stale_running_task_is_reconciled(self):
        rc, r = self.run_task()
        f = self.state / "tasks" / r["task"] / "task.json"
        d = json.loads(f.read_text())
        d.update(status="running", pid=2 ** 22 + 12345, stop_reason=None)  # a pid that does not exist
        f.write_text(json.dumps(d))
        code = ("import sys; sys.path.insert(0, sys.argv[1]); from agentkit import task; "
                "print(task.reconcile_stale())")
        out = subprocess.run([sys.executable, "-c", code, str(HERE.parent)], capture_output=True, text=True,
                             env=self.env, check=True).stdout
        self.assertIn(r["task"], out)
        d = json.loads(f.read_text())
        self.assertEqual((d["status"], d["stop_reason"]), ("error", "interrupted"))


if __name__ == "__main__":
    unittest.main()


class CompeteTest(RepoFixture):
    def test_best_candidate_by_evidence_is_merged_and_the_other_discarded(self):
        # call 1 writes a small change, call 2 a larger one; both are approved
        self.script("implement-1.sh", "printf 'def div(a, b):\\n    return a / b\\n' >> calc.py\n")
        self.script("implement-2.sh", "printf 'def div(a, b):\\n    x = a\\n    y = b\\n    return x / y\\n' >> calc.py\n")
        p = subprocess.run([str(HERE.parent / "bin" / "ageha"), "compete", "-n", "2", "-C", str(self.repo),
                            "--mode", "local", str(self.spec)], capture_output=True, text=True, env=self.env,
                           timeout=120)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("Adopted", p.stdout)
        merged = self.git("show", "main:calc.py")
        self.assertIn("return a / b", merged)  # the smaller diff won
        self.assertNotIn("x = a", merged)
        statuses = sorted(json.loads(f.read_text())["status"] for f in (self.state / "tasks").glob("*/task.json"))
        self.assertEqual(statuses, ["discarded", "merged"])

    def test_held_run_does_not_merge(self):
        self.script("implement-1.sh", "echo '# x' >> calc.py\n")
        env = {**self.env, "AGENTKIT_HOLD": "1"}
        p = subprocess.run([str(AGENT_TASK), "run", "-C", str(self.repo), "--mode", "local", str(self.spec)],
                           capture_output=True, text=True, env=env)
        r = json.loads(p.stdout[p.stdout.index("{\n"):])
        self.assertEqual((r["status"], r["stop_reason"]), ("needs_human", "held"))
        self.assertEqual(self.git("rev-list", "--count", "main"), "1")


class NewIdTest(unittest.TestCase):
    def test_parallel_allocations_are_unique(self):
        from concurrent.futures import ThreadPoolExecutor
        from agentkit import store
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(store, "ROOT", Path(tmp)):
            with ThreadPoolExecutor(8) as pool:
                ids = list(pool.map(lambda _: store.new_id("same title"), range(16)))
        self.assertEqual(len(set(ids)), 16)


class FailurePrintTest(unittest.TestCase):
    """Two verification failures are 'the same' by their output, not by the exit code alone (lifecycle/S3)."""

    def test_durations_and_temp_paths_do_not_count_but_the_failure_does(self):
        from agentkit import task, verify
        def r(tail):
            return verify.Result(False, "make verify", "exit 2", tail)
        a = task._failure_print(r("FAIL: test_div\nRan 655 tests in 103.2s\n/tmp/tmpab12/x"))
        self.assertEqual(a, task._failure_print(r("FAIL: test_div\nRan 655 tests in 99.8s\n/tmp/tmpzz/x")))
        self.assertNotEqual(a, task._failure_print(r("FAIL: test_mod\nRan 655 tests in 103.2s\n/tmp/tmpab12/x")))
        self.assertEqual(task._failure_print(verify.Result(True, "make verify", "exit 0", "")), "")

    def test_a_new_missing_file_is_a_new_failure_but_a_new_pid_is_not(self):
        from agentkit import task, verify
        def p(tail):
            return task._failure_print(verify.Result(False, "make verify", "exit 1", tail))
        self.assertNotEqual(p("Missing required file: /tmp/tmpa1/source.csv"),
                            p("Missing required file: /tmp/tmpb2/report.csv"))
        self.assertEqual(p("worker 4121: Required report missing"), p("worker 5307: Required report missing"))
        self.assertNotEqual(p("make: *** [Makefile:2: verify] Error 1"), p("make: *** [Makefile:3: verify] Error 1"))
