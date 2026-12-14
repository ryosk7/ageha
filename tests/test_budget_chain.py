"""Work that merged after its resumes does not count against the redesign budget (roadmap process/S8)."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from agentkit import store, task  # noqa: E402
from agentkit.store import Status  # noqa: E402

REF = "demo/S1"


class BudgetChainTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name) / "repo"  # not a git repository: its key is the path itself
        self.repo.mkdir()
        self._root, store.ROOT = store.ROOT, Path(self.tmp.name) / "state"
        # budget 0 for the step: any counted task is reported, with the count in the message
        patcher = mock.patch.object(task.tunables, "value", side_effect=lambda name: 0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        store.ROOT = self._root
        self.tmp.cleanup()

    def add(self, tid, status, stop_reason=None, resumed_from=None):
        store.Task(id=tid, repo=str(self.repo), base="main", base_sha="0" * 40, mode="local", title=tid,
                   status=status, rounds=[{"n": 1}], stop_reason=stop_reason, resumed_from=resumed_from,
                   context={"roadmap": REF}).save()

    def counted(self) -> int:
        msg = task.redesign_budget(self.repo, REF)
        return int(msg.split(" has had ")[1].split()[0]) if msg else 0

    def chain(self):
        # as the resume path leaves it: superseded tasks are discarded and keep their stop reason
        self.add("a", Status.DISCARDED, "intent")
        self.add("b", Status.DISCARDED, "consult", resumed_from="a")

    def test_a_chain_that_merged_counts_no_redesign(self):  # G1
        self.chain()
        self.add("c", Status.MERGED, resumed_from="b")
        self.assertEqual(self.counted(), 0)

    def test_the_chain_without_its_merge_counts_as_today(self):  # G2
        self.chain()
        self.assertEqual(self.counted(), 2)

    def test_a_merge_does_not_excuse_tasks_outside_its_chain(self):
        self.chain()
        self.add("x", Status.DISCARDED, "no_progress")  # discarded by hand, continued by nobody
        self.add("c", Status.MERGED, resumed_from="b")
        self.assertEqual(self.counted(), 1)

    def test_a_missing_predecessor_ends_the_walk(self):  # G3
        self.add("b", Status.DISCARDED, "consult", resumed_from="gone")
        self.add("c", Status.MERGED, resumed_from="b")
        self.assertEqual(self.counted(), 0)

    def test_a_cycle_ends_the_walk(self):  # G3
        self.add("a", Status.DISCARDED, "intent", resumed_from="c")
        self.add("b", Status.DISCARDED, "consult", resumed_from="a")
        self.add("c", Status.MERGED, resumed_from="b")
        self.add("d", Status.DISCARDED, "intent", resumed_from="e")
        self.add("e", Status.DISCARDED, "consult", resumed_from="d")
        self.assertEqual(self.counted(), 2)  # d and e: a cycle no merge continues still counts


if __name__ == "__main__":
    unittest.main()
