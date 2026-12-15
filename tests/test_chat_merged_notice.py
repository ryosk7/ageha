"""The chat's first lines say how many changes merged without the person since they last looked (roadmap team/S6,
D-0051; ageha/chat.py merged_line), without marking them seen."""

import io
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from ageha import chat  # noqa: E402
from agentkit import autorevert, events, store  # noqa: E402
from agentkit.store import Status, Task  # noqa: E402

LINE = ("{n} changes merged without you since you last looked: `ageha merged` lists them, "
        "`ageha revert ID` undoes one.")


def _quit(prompt=""):
    return "/quit"


class ChatMergedNoticeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self._env = mock.patch.dict(os.environ, {
            "AGEHA_STATE_DIR": str(base / "chat"),
            "AGEHA_SETTINGS_DIR": str(base / "no-settings"),
            "AGEHA_MODELS_OVERLAY": str(base / "no-overlay.json"),
        })
        self._env.start()
        self._root = mock.patch.object(store, "ROOT", base / "state")
        self._root.start()

    def tearDown(self):
        self._root.stop()
        self._env.stop()
        self.tmp.cleanup()

    def auto_merged(self, tid):
        Task(id=tid, repo="", base="main", base_sha="0" * 40, mode="remote", title=f"title {tid}",
             status=Status.MERGED, merge_commit="abc", pr_url="https://github.com/o/r/pull/1").save()
        events.append(tid, "merged", commit="abc", pr="https://github.com/o/r/pull/1", human=False)

    def start(self) -> str:
        out = io.StringIO()
        self.assertEqual(chat.run(input_fn=_quit, out=out), 0)
        return out.getvalue()

    def test_two_unseen_merges_give_the_line_and_mark_nothing_seen(self):  # G1, G3
        self.auto_merged("t-a")
        self.auto_merged("t-b")
        self.assertIn(LINE.format(n=2), self.start())
        self.assertFalse((store.ROOT / "merged.seen").exists())
        self.assertIn(LINE.format(n=2), self.start())  # a second start still reports them
        self.assertEqual(len(autorevert.unseen(time.time())), 2)

    def test_none_gives_no_line(self):  # G1
        self.assertNotIn("merged without you", self.start())

    def test_a_failure_reading_them_adds_nothing(self):
        with mock.patch.object(autorevert, "unseen", side_effect=OSError("broken")):
            text = self.start()
        self.assertNotIn("merged without you", text)
        self.assertNotIn("Traceback", text)


if __name__ == "__main__":
    unittest.main()
