"""The shared issue store (agentkit/issues.py) and `ageha issues` (team/S10, D-0054)."""

import json
import multiprocessing
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentkit import events, issues, store  # noqa: E402

RUN = "import sys; sys.path.insert(0, sys.argv.pop(1)); from ageha.cli import main; sys.exit(main())"


def _file_many(state: str, who: str, n: int) -> list[str]:
    store.ROOT = Path(state)
    return [issues.file(f"{who} {k}", "", "bug", who).id for k in range(n)]


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.state = self.base / "state"
        self.root = mock.patch.object(store, "ROOT", self.state)
        self.root.start()

    def tearDown(self):
        self.root.stop()
        self.tmp.cleanup()

    def ageha(self, *args, stdin=""):
        env = {**os.environ, "AGENTKIT_STATE_DIR": str(self.state), "AGEHA_SETTINGS_DIR": str(self.base / "settings"),
               "AGEHA_ONBOARDING": "0", "AGENT_TO_AGENT": "1"}
        return subprocess.run([sys.executable, "-I", "-c", RUN, str(ROOT), "issues", *args], input=stdin,
                              capture_output=True, text=True, env=env, cwd=self.base, timeout=60)

    def written(self) -> set[Path]:
        return {p for p in self.base.rglob("*") if p.is_file()}


class StoreTest(Fixture):
    def test_file_get_and_fields(self):
        i = issues.file("Title\nsecond  line", "body\n", "flaky", "manager")
        self.assertEqual(i.id, "I-0001")
        got = issues.get("I-0001")
        self.assertEqual((got.title, got.body, got.kind, got.filed_by, got.owner, got.state, got.task, got.key),
                         ("Title\nsecond  line", "body\n", "flaky", "manager", "", "open", "", ""))
        self.assertEqual([h["what"] for h in got.history], ["filed"])
        self.assertEqual(set(got.to_dict()), {"id", "title", "body", "kind", "filed_by", "owner", "state", "task",
                                              "key", "created", "updated", "history"})

    def test_g1_same_key_dedupes_until_closed(self):
        a = issues.file("t", "b", "k", "manager", key="K")
        b = issues.file("t2", "b2", "k", "pdm", key="K")
        self.assertEqual(a.id, b.id)
        self.assertEqual(len(issues.all()), 1)
        self.assertEqual([h["what"] for h in issues.get(a.id).history], ["filed", "seen_again"])
        issues.take(a.id, "sre")
        self.assertEqual(issues.file("t", "b", "k", "manager", key="K").id, a.id)  # taken is not closed
        issues.close(a.id, "sre", "fixed")
        c = issues.file("t", "b", "k", "manager", key="K")
        self.assertNotEqual(c.id, a.id)
        self.assertEqual(c.state, "open")
        self.assertNotEqual(issues.file("t", "b", "k", "manager").id, issues.file("t", "b", "k", "manager").id)

    def test_g2_ids_unique_across_processes(self):
        ctx = multiprocessing.get_context("spawn")
        with ctx.Pool(4) as pool:
            results = pool.starmap(_file_many, [(str(self.state), f"p{n}", 10) for n in range(4)])
        ids = [i for r in results for i in r]
        self.assertEqual(len(set(ids)), 40)
        self.assertEqual(sorted(ids), [f"I-{n:04d}" for n in range(1, 41)])
        self.assertEqual(len(list((self.state / "issues").glob("I-*.json"))), 40)
        self.assertEqual([i.id for i in issues.all()], sorted(ids))
        for r in results:  # each process sees its own ids increase
            self.assertEqual(r, sorted(r))

    def test_g3_changes_add_one_history_entry(self):
        i = issues.file("t", "b", "k", "manager")
        for change, who, what in ((lambda: issues.take(i.id, "sre"), "sre", "taken"),
                                  (lambda: issues.comment(i.id, "pdm", "note\nmore"), "pdm", "comment"),
                                  (lambda: issues.close(i.id, "sre", "done"), "sre", "closed")):
            before = issues.get(i.id)
            time.sleep(0.01)
            after = change()
            self.assertEqual(len(after.history), len(before.history) + 1)
            h = after.history[-1]
            self.assertEqual((h["who"], h["what"]), (who, what))
            self.assertGreater(h["ts"], before.updated)
            self.assertEqual(after.updated, h["ts"])
            self.assertEqual(issues.get(i.id).to_dict(), after.to_dict())
        got = issues.get(i.id)
        self.assertEqual((got.state, got.owner), ("closed", "sre"))
        self.assertEqual(got.history[2]["text"], "note\nmore")
        self.assertEqual(got.history[3]["text"], "done")

    def test_g4_errors(self):
        i = issues.file("t", "b", "k", "manager")
        issues.close(i.id, "person", "no")
        with self.assertRaises(issues.IssueError):
            issues.close(i.id, "person", "again")
        with self.assertRaises(issues.IssueError):
            issues.take(i.id, "sre")
        for bad in ("I-9999", "../x", ""):
            with self.assertRaises(issues.IssueError):
                issues.get(bad)
            with self.assertRaises(issues.IssueError):
                issues.comment(bad, "x", "y")

    def test_all_filters_by_state_and_ignores_other_files(self):
        a = issues.file("a", "", "k", "m")
        b = issues.file("b", "", "k", "m")
        issues.close(a.id, "m", "r")
        (self.state / "issues" / ".tmp-x.json").write_text("{")
        self.assertEqual([i.id for i in issues.all()], [a.id, b.id])
        self.assertEqual([i.id for i in issues.all("open")], [b.id])
        self.assertEqual(issues.file("c", "", "k", "m").id, "I-0003")

    def test_event_only_for_task_linked_issues(self):
        issues.file("t", "", "k", "m")
        self.assertEqual(events.task_ids(), [])
        i = issues.file("t", "", "k", "m", task="T1")
        issues.take(i.id, "sre")
        self.assertEqual([(e.type, e.payload) for e in events.for_task("T1")],
                         [("issue", {"id": i.id, "what": "filed", "who": "m"}),
                          ("issue", {"id": i.id, "what": "taken", "who": "sre"})])

    def test_g7_writes_only_under_issues_and_event_log(self):
        issues.file("t", "", "k", "m")
        self.assertTrue(all(p.is_relative_to(self.state / "issues") for p in self.written()))
        issues.file("t", "", "k", "m", task="T1")
        allowed = {self.state / "issues"}
        for p in self.written():
            self.assertTrue(any(p.is_relative_to(a) for a in allowed) or p.name.startswith("events.db"), p)


class CliTest(Fixture):
    def test_g6_commands_change_the_store_and_print_one_line(self):
        r = self.ageha("file", "--title", "Slow\ntests", "--kind", "perf", "--by", "manager", stdin="body ü\n")
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "I-0001\n", ""))
        self.assertEqual(issues.get("I-0001").body, "body ü\n")
        r = self.ageha("file", "--title", "Empty", "--kind", "k", "--by", "pdm", "--key", "K")
        self.assertEqual(r.stdout, "I-0002\n")
        self.assertEqual(issues.get("I-0002").body, "")
        r = self.ageha("file", "--title", "Empty", "--kind", "k", "--by", "pdm", "--key", "K")
        self.assertEqual(r.stdout, "I-0002 seen again\n")
        r = self.ageha("take", "I-0001", "--by", "sre")
        self.assertEqual((r.returncode, len(r.stdout.splitlines())), (0, 1))
        self.assertEqual((issues.get("I-0001").state, issues.get("I-0001").owner), ("taken", "sre"))
        r = self.ageha("comment", "I-0001", "--by", "sre", stdin="measured\n")
        self.assertEqual((r.returncode, len(r.stdout.splitlines())), (0, 1))
        self.assertEqual(issues.get("I-0001").history[-1]["text"], "measured\n")
        r = self.ageha("close", "I-0001", "fixed in PR")
        self.assertEqual((r.returncode, len(r.stdout.splitlines())), (0, 1))
        h = issues.get("I-0001").history[-1]
        self.assertEqual((h["who"], h["what"], h["text"]), ("person", "closed", "fixed in PR"))
        self.assertEqual(issues.get("I-0001").state, "closed")
        r = self.ageha("close", "I-0002", "--by", "sre", "dup")
        self.assertEqual(issues.get("I-0002").history[-1]["who"], "sre")

    def test_g4_cli_errors_one_line_exit_2(self):
        issues.close(issues.file("t", "", "k", "m").id, "m", "r")
        for args in (("close", "I-0001", "again"), ("show", "I-0042"), ("take", "I-0042", "--by", "x"),
                     ("comment", "I-0042", "--by", "x")):
            r = self.ageha(*args)
            self.assertEqual(r.returncode, 2, args)
            self.assertEqual(len(r.stderr.strip().splitlines()), 1, r.stderr)
            self.assertEqual(r.stdout, "")

    def test_g5_list_and_json(self):
        a = issues.file("open one\n  wrapped", "", "bug", "m")
        b = issues.file("taken one", "", "perf", "m")
        c = issues.file("closed one", "", "bug", "m")
        issues.take(b.id, "sre")
        issues.close(c.id, "m", "r")
        r = self.ageha("--json")
        self.assertEqual([d["id"] for d in json.loads(r.stdout)], [a.id, b.id])
        self.assertEqual(json.loads(r.stdout)[0], issues.get(a.id).to_dict())
        r = self.ageha("--all", "--json")
        self.assertEqual([d["id"] for d in json.loads(r.stdout)], [a.id, b.id, c.id])
        lines = self.ageha().stdout.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0].split("\t")[:4] + lines[0].split("\t")[5:], ["I-0001", "open", "-", "bug",
                                                                               "open one wrapped"])
        self.assertEqual(lines[1].split("\t")[:4], ["I-0002", "taken", "sre", "perf"])
        self.assertEqual(len(self.ageha("--all").stdout.splitlines()), 3)

    def test_show(self):
        i = issues.file("t", "line1\nline2", "k", "m")
        issues.comment(i.id, "sre", "looked")
        out = self.ageha("show", i.id).stdout
        self.assertIn("line1\nline2", out)
        self.assertIn("sre comment: looked", out)
        self.assertIn("m filed", out)
        self.assertEqual(json.loads(self.ageha("show", i.id, "--json").stdout), issues.get(i.id).to_dict())

    def _task(self, long_id: str) -> None:
        d = self.state / "tasks" / long_id
        d.mkdir(parents=True)
        (d / "task.json").write_text("{}")

    def test_task_short_id_resolves_to_long_id(self):
        long_id = "20261215-000000-some-task"
        self._task(long_id)
        r = self.ageha("file", "--title", "t", "--kind", "k", "--by", "manager", "--task", store.short_id(long_id))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(issues.get("I-0001").task, long_id)
        self.assertEqual([(e.type, e.payload["id"]) for e in events.for_task(long_id)], [("issue", "I-0001")])
        r = self.ageha("file", "--title", "t", "--kind", "k", "--by", "manager", "--task", "nomatch-id")
        self.assertEqual(issues.get("I-0002").task, "nomatch-id")

    def test_ambiguous_task_prefix_exits_2(self):
        self._task("20261215-000000-aaa")
        self._task("20261215-000001-bbb")
        r = self.ageha("file", "--title", "t", "--kind", "k", "--by", "manager", "--task", "2026")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(len(r.stderr.strip().splitlines()), 1, r.stderr)
        self.assertIn("ambiguous", r.stderr)
        self.assertEqual(issues.all(), [])


if __name__ == "__main__":
    unittest.main()
