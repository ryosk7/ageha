"""`/doing` in the chat: what each running task's models are doing, read from their actions (chat/S7)."""

import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from ageha import board, chat, chatlog, fleet  # noqa: E402
from agentkit import store  # noqa: E402


def _task(tid, title, created, status="running", pid=100):
    return SimpleNamespace(id=tid, title=title, created=created, status=SimpleNamespace(value=status), pid=pid)


class DoingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._env = mock.patch.dict(os.environ, {
            "AGEHA_STATE_DIR": self.tmp.name,
            "AGEHA_SETTINGS_DIR": str(Path(self.tmp.name) / "no-settings"),
            "AGEHA_MODELS_OVERLAY": str(Path(self.tmp.name) / "no-overlay.json"),
        })
        self._env.start()
        self.log = chatlog.ChatLog()
        self.log.add_message("you", "hello")
        self.before = tuple(self.log.view().messages)

    def tearDown(self):
        self._env.stop()
        self.tmp.cleanup()

    def _doing(self, tasks, actions=None, *, args=(), alive=lambda pid: pid != 0, actions_error=None):
        out = io.StringIO()
        acts = actions or {}
        side = actions_error if actions_error is not None else (lambda t: list(acts.get(t.id, [])))
        with mock.patch.object(store, "all_tasks", return_value=tasks), \
                mock.patch.object(store, "pid_alive", side_effect=alive), \
                mock.patch.object(fleet, "task_actions", side_effect=side):
            chat._handle_command("/doing", list(args), log=self.log, start_dir=Path(self.tmp.name),
                                 input_fn=lambda _p="": "", stream=out)
        self.assertEqual(self.log.view().messages, self.before)  # G2: nothing written to the chat log
        return out.getvalue().splitlines()

    def test_lists_running_tasks_oldest_first_with_each_models_latest_action(self):
        tasks = [
            _task("t-new", "Newer task", 20.0),
            _task("t-done", "Finished", 5.0, status="merged"),
            _task("t-dead", "Dead process", 6.0, pid=0),
            _task("t-old", "Older task", 10.0),
        ]
        actions = {
            "t-old": [
                board.Action(1.0, "implementer", "edit a.py", seq=1),
                board.Action(2.0, "reviewer", "read spec", seq=1),
                board.Action(3.0, "implementer", "run make verify", seq=2),
                board.Action(3.0, "reviewer", "write verdict", seq=3),
            ],
        }
        lines = self._doing(tasks, actions)
        self.assertEqual(lines, [
            "t-old  Older task",
            "  implementer: run make verify",
            "  reviewer: write verdict",
            "t-new  Newer task",
            "  No activity yet.",
        ])

    def test_no_running_task(self):
        self.assertEqual(self._doing([_task("t", "x", 1.0, status="merged")]), ["No tasks are running."])
        self.assertEqual(self._doing([]), ["No tasks are running."])

    def test_arguments_print_usage(self):
        self.assertEqual(self._doing([_task("t", "x", 1.0)], args=["now"]), ["Usage: /doing"])

    def test_read_error_is_reported_and_the_whole_command_aborts(self):
        tasks = [_task("t-a", "A", 1.0), _task("t-b", "B", 2.0)]

        def boom(t):
            if t.id == "t-b":
                raise OSError("disk \x1b[31mgone")
            return [board.Action(1.0, "implementer", "edit")]

        lines = self._doing(tasks, actions_error=boom)
        self.assertEqual(lines, ["Could not read activity: disk ?[31mgone"])

    def test_error_from_listing_tasks_is_reported(self):
        out = io.StringIO()
        with mock.patch.object(store, "all_tasks", side_effect=ValueError("bad task file")):
            chat._handle_command("/doing", [], log=self.log, start_dir=Path(self.tmp.name),
                                 input_fn=lambda _p="": "", stream=out)
        self.assertEqual(out.getvalue().splitlines(), ["Could not read activity: bad task file"])
        self.assertEqual(self.log.view().messages, self.before)

    def test_the_chat_goes_on_after_a_read_error(self):
        out = io.StringIO()
        script = iter(["/doing", "/quit"])
        with mock.patch.object(store, "all_tasks", side_effect=OSError("unreadable")):
            rc = chat.run(input_fn=lambda _p="": next(script), out=out)
        self.assertEqual(rc, 0)
        self.assertIn("Could not read activity: unreadable", out.getvalue())
        self.assertEqual(self.log.view().messages, self.before)

    def test_control_characters_print_as_question_marks_and_other_text_is_kept(self):
        tasks = [_task("t-\x1b1", "Title\r\u009b with 日本語", 1.0)]
        actions = {"t-\x1b1": [board.Action(1.0, "rev‎iewer", "clear \x1b[2J screen")]}
        text = "\n".join(self._doing(tasks, actions))
        self.assertNotIn("\x1b", text)
        self.assertTrue(all(c.isprintable() for c in text.replace("\n", "")))
        self.assertEqual(text.splitlines(), [
            "t-?1  Title?? with 日本語",
            "  rev?iewer: clear ?[2J screen",
        ])

    def test_help_lists_doing_after_team(self):
        lines = chat.HELP_TEXT.splitlines()
        team = next(i for i, line in enumerate(lines) if line.lstrip().startswith("/team"))
        self.assertEqual(lines[team + 1], "  /doing         show what each running task's models are doing")

    def test_chat_does_not_import_the_tui(self):
        source = (HERE.parent / "ageha" / "chat.py").read_text()
        self.assertNotIn("tui", source)


if __name__ == "__main__":
    unittest.main()
