"""ageha/chatlog.py: the chat log on SQLite, shared by several processes and kept across crashes."""

import multiprocessing as mp
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from ageha import chatlog  # noqa: E402
from agentkit import tunables  # noqa: E402


def _add_messages(conversation, author, n, start):
    log = chatlog.ChatLog(conversation)
    for i in range(start, start + n):
        log.add_message(author, f"{author}-{i}")


def _claim(conversation, message_id, bot, barrier, result_q):
    if barrier is not None:
        barrier.wait(timeout=60)
    result_q.put(chatlog.ChatLog(conversation).claim_turn(bot, message_id))


def _claim_and_exit(conversation, message_id, bot):
    chatlog.ChatLog(conversation).claim_turn(bot, message_id)
    # exits without ending the turn: a window that closed or crashed mid-reply


def _hold_lock(db_path, ready, hold_s, go=None):
    """Holds an EXCLUSIVE lock on the database for hold_s seconds. With `go`, the countdown starts only once
    the test sets it (right before its timed call), so a slow scheduler cannot shorten the observed wait."""
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.execute("BEGIN EXCLUSIVE")
    ready.set()
    if go is not None:
        go.wait(timeout=30)
    time.sleep(hold_s)
    conn.execute("COMMIT")
    conn.close()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.facts = tempfile.TemporaryDirectory()
        self._prev_env = {k: os.environ.get(k) for k in ("AGEHA_STATE_DIR", "AGEHA_FACTS_DIR")}  # restored
        os.environ["AGEHA_STATE_DIR"] = self.tmp.name  # resolved on the call, after the import
        os.environ["AGEHA_FACTS_DIR"] = self.facts.name  # _connect reads a tunable: never the real facts dir
        self.log = chatlog.ChatLog()
        self.db = Path(self.tmp.name) / "chat.db"

    def tearDown(self):
        for k, v in self._prev_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()
        self.facts.cleanup()

    def raw(self):
        return sqlite3.connect(str(self.db), timeout=10)

    def snapshot(self):
        self.log.view()  # makes sure the schema exists (the constructor never touches the database)
        conn = self.raw()
        out = (conn.execute("SELECT * FROM messages ORDER BY seq").fetchall(),
               conn.execute("SELECT * FROM turns ORDER BY id").fetchall(),
               conn.execute("PRAGMA user_version").fetchone()[0])
        conn.close()
        return out

    def assert_chatlog_error(self, fn):
        with self.assertRaises(chatlog.ChatLogError):
            fn()


class OpenAndSchemaTest(Base):
    def test_view_of_a_new_database_is_empty_and_creates_version_1(self):
        v = self.log.view()
        self.assertEqual(v, chatlog.View(messages=(), turns={}, interrupted=frozenset(), last_seq=0))
        self.assertTrue(self.db.is_file())
        conn = self.raw()
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 1)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        conn.close()
        self.assertEqual(tables, {"messages", "turns"})

    def test_reopening_a_version_1_database_works(self):
        mid = self.log.add_message("you", "one")
        log2 = chatlog.ChatLog()
        v = log2.view()
        self.assertEqual([(m["id"], m["text"]) for m in v.messages], [(mid, "one")])
        self.assertEqual(v.last_seq, 1)
        log2.add_message("you", "two")
        self.assertEqual(self.log.view().last_seq, 2)

    def test_a_database_with_user_version_2_raises_from_a_method_call(self):
        self.log.view()  # version 1
        conn = self.raw()
        conn.execute("PRAGMA user_version = 2")
        conn.commit()
        conn.close()
        log = chatlog.ChatLog()  # the constructor must never touch the database
        self.assert_chatlog_error(log.view)
        self.assert_chatlog_error(lambda: log.add_message("you", "x"))
        self.assert_chatlog_error(lambda: log.claim_turn("alpha", "whatever"))

    def test_a_failed_schema_creation_leaves_no_partial_schema(self):
        # A `turns` table that already exists (user_version still 0): the second CREATE fails, and the
        # whole creation, including the first table, must roll back in one transaction.
        conn = sqlite3.connect(str(self.db))
        conn.execute("CREATE TABLE turns (id TEXT PRIMARY KEY)")
        conn.commit()
        conn.close()
        self.assert_chatlog_error(self.log.view)
        conn = self.raw()
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 0)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        conn.close()
        self.assertEqual(tables, {"turns"})  # the `messages` table was rolled back


class MessagesTest(Base):
    def test_add_message_returns_a_new_id_and_view_shows_it(self):
        mid = self.log.add_message("you", "hello")
        v = self.log.view()
        self.assertEqual(len(v.messages), 1)
        m = v.messages[0]
        self.assertEqual(m, {"id": mid, "author": "you", "text": "hello", "reply_to": None, "ts": m["ts"]})
        self.assertGreater(m["ts"], 0)
        self.assertEqual(v.last_seq, 1)

    def test_reply_to_places_the_message_in_seq_order_after_its_parent(self):
        a = self.log.add_message("you", "a")
        self.log.add_message("you", "b")
        c = self.log.add_message("you", "c", reply_to=a)
        v = self.log.view()
        self.assertEqual([m["text"] for m in v.messages], ["a", "b", "c"])
        self.assertEqual(v.messages[2]["reply_to"], a)
        self.assertEqual(v.messages[2]["id"], c)

    def test_two_processes_adding_messages_lose_none(self):
        p1 = mp.Process(target=_add_messages, args=("main", "you", 200, 0))
        p2 = mp.Process(target=_add_messages, args=("main", "alpha", 200, 0))
        p1.start()
        p2.start()
        p1.join(timeout=60)
        p2.join(timeout=60)
        self.assertEqual((p1.exitcode, p2.exitcode), (0, 0))
        conn = self.raw()
        rows = conn.execute("SELECT seq, author, text FROM messages ORDER BY seq").fetchall()
        conn.close()
        self.assertEqual(len(rows), 400)
        self.assertEqual([r[0] for r in rows], list(range(1, 401)))  # unique, increasing
        self.assertEqual({r[1] for r in rows}, {"you", "alpha"})
        self.assertEqual(len({r[2] for r in rows}), 400)

    def test_two_conversations_are_kept_apart_in_one_database(self):
        other = chatlog.ChatLog("other")
        a = self.log.add_message("you", "main message")
        b = other.add_message("you", "other message")
        self.assertEqual([m["id"] for m in self.log.view().messages], [a])
        self.assertEqual([m["id"] for m in other.view().messages], [b])
        self.assertEqual(self.log.view().last_seq, 1)
        self.assertEqual(other.view().last_seq, 2)  # seq is one counter for the whole database
        with self.assertRaises(chatlog.ChatLogError):  # b exists, but not in this conversation
            self.log.add_message("you", "x", reply_to=b)


class TurnsTest(Base):
    def test_claim_turn_starts_a_running_turn_of_this_process(self):
        mid = self.log.add_message("you", "hi")
        tid = self.log.claim_turn("alpha", mid)
        v = self.log.view()
        self.assertEqual(len(v.turns), 1)
        t = v.turns[tid]
        self.assertEqual(t["bot"], "alpha")
        self.assertEqual(t["for_message"], mid)
        self.assertEqual(t["state"], "running")
        self.assertEqual(t["pid"], os.getpid())
        self.assertIsInstance(t["start_time"], int)
        self.assertGreater(t["started"], 0)
        self.assertIsNone(t["session_id"])
        self.assertIsNone(t["error"])
        self.assertIsNone(t["ended"])
        self.assertNotIn(tid, v.interrupted)  # this process is still here

    def test_claiming_the_same_message_twice_returns_none(self):
        mid = self.log.add_message("you", "hi")
        tid = self.log.claim_turn("alpha", mid)
        self.assertIsNone(self.log.claim_turn("alpha", mid))
        self.assertIsNotNone(self.log.claim_turn("beta", mid))  # a different bot may claim it
        self.assertEqual(len(self.log.view().turns), 2)

    def test_reclaiming_a_message_with_a_finished_turn_returns_none(self):
        # a bot never answers one message twice: in any state, not only while running
        for state, kw in (("done", {"text": "ok"}), ("failed", {"error": "x"}), ("cancelled", {})):
            mid = self.log.add_message("you", f"m-{state}")
            tid = self.log.claim_turn("alpha", mid)
            self.log.end_turn(tid, state, **kw)
            self.assertIsNone(self.log.claim_turn("alpha", mid), f"state {state}")

    def test_the_name_you_is_refused_as_a_bot_name(self):
        # "you" is reserved for the person: bots can never claim turns or look up sessions under it
        mid = self.log.add_message("you", "hi")
        before = self.snapshot()
        self.assert_chatlog_error(lambda: self.log.claim_turn("you", mid))
        self.assert_chatlog_error(lambda: self.log.session_id("you"))
        self.assertEqual(self.snapshot(), before)

    def test_racing_claimers_get_exactly_one_id(self):
        mid = self.log.add_message("you", "hi")
        barrier = mp.Barrier(3)
        result_q = mp.Queue()
        procs = [mp.Process(target=_claim, args=("main", mid, "alpha", barrier, result_q)) for _ in range(3)]
        for p in procs:
            p.start()
        for p in procs:
            p.join(timeout=60)
            self.assertEqual(p.exitcode, 0)
        got = [result_q.get(timeout=10) for _ in procs]
        self.assertEqual(sum(g is not None for g in got), 1)  # exactly one caller is authorized
        self.assertEqual(sum(g is None for g in got), 2)
        conn = self.raw()
        rows = conn.execute("SELECT id, state FROM turns WHERE for_message=? AND bot='alpha'",
                            (mid,)).fetchall()
        conn.close()
        self.assertEqual(len(rows), 1)  # and exactly one row exists
        self.assertIn(rows[0][0], got)  # the winner's id is what it returned
        v = self.log.view()
        self.assertEqual(list(v.turns), [rows[0][0]])
        self.assertEqual(v.turns[rows[0][0]]["state"], "running")

    def test_end_turn_done_inserts_the_reply_after_its_message(self):
        mid = self.log.add_message("you", "question")
        tid = self.log.claim_turn("alpha", mid)
        self.log.end_turn(tid, "done", text="the answer", session_id="sess-1")
        v = self.log.view()
        self.assertEqual([m["text"] for m in v.messages], ["question", "the answer"])
        ids = [m["id"] for m in v.messages]
        self.assertGreater(ids.index(tid), ids.index(mid))  # after its message, in seq order
        reply = v.messages[1]
        self.assertEqual(reply["id"], tid)  # the reply message carries the turn id
        self.assertEqual(reply["author"], "alpha")
        self.assertEqual(reply["reply_to"], mid)
        self.assertEqual(v.turns[tid]["state"], "done")
        self.assertEqual(v.turns[tid]["session_id"], "sess-1")
        self.assertIsNotNone(v.turns[tid]["ended"])
        self.assertEqual(self.log.session_id("alpha"), "sess-1")

    def test_other_messages_may_come_between_a_message_and_its_reply(self):
        # the criterion is seq order, not adjacency: other windows write in the meantime
        mid = self.log.add_message("you", "question")
        tid = self.log.claim_turn("alpha", mid)
        self.log.add_message("you", "unrelated")
        self.log.end_turn(tid, "done", text="the answer")
        v = self.log.view()
        self.assertEqual([m["text"] for m in v.messages], ["question", "unrelated", "the answer"])
        ids = [m["id"] for m in v.messages]
        self.assertGreater(ids.index(tid), ids.index(mid))

    def test_two_bots_answer_the_same_message(self):
        # several bots may answer one message (a bot never answers it twice): both replies land
        # after the question, in seq order, with no adjacency promised
        mid = self.log.add_message("you", "question")
        t1 = self.log.claim_turn("alpha", mid)
        t2 = self.log.claim_turn("beta", mid)
        self.log.add_message("you", "unrelated")
        self.log.end_turn(t1, "done", text="answer one")
        self.log.end_turn(t2, "done", text="answer two")
        v = self.log.view()
        self.assertEqual([m["text"] for m in v.messages],
                         ["question", "unrelated", "answer one", "answer two"])
        ids = [m["id"] for m in v.messages]
        self.assertGreater(ids.index(t1), ids.index(mid))
        self.assertGreater(ids.index(t2), ids.index(mid))

    def test_session_id_is_the_done_turn_with_the_highest_seq_reply(self):
        m1 = self.log.add_message("you", "1")
        m2 = self.log.add_message("you", "2")
        t1 = self.log.claim_turn("alpha", m1)
        t2 = self.log.claim_turn("alpha", m2)
        self.log.end_turn(t1, "done", text="r1", session_id="sess-old")
        self.log.end_turn(t2, "done", text="r2", session_id="sess-new")
        self.assertEqual(self.log.session_id("alpha"), "sess-new")
        m3 = self.log.add_message("you", "3")
        t3 = self.log.claim_turn("alpha", m3)
        self.log.end_turn(t3, "done", text="r3")  # no session id
        self.assertEqual(self.log.session_id("alpha"), "sess-new")
        # the lookup covers this conversation only: a later done turn of the same bot in another
        # conversation, with its own session id, must not win here
        other = chatlog.ChatLog("other")
        omid = other.add_message("you", "4")
        otid = other.claim_turn("alpha", omid)
        other.end_turn(otid, "done", text="r4", session_id="sess-other")
        self.assertEqual(self.log.session_id("alpha"), "sess-new")
        self.assertEqual(other.session_id("alpha"), "sess-other")
        self.assertIsNone(self.log.session_id("beta"))

    def test_failed_and_cancelled_end_turns(self):
        m1 = self.log.add_message("you", "a")
        m2 = self.log.add_message("you", "b")
        t1 = self.log.claim_turn("alpha", m1)
        t2 = self.log.claim_turn("alpha", m2)
        self.log.end_turn(t1, "failed", error="it broke")
        self.log.end_turn(t2, "cancelled")
        v = self.log.view()
        self.assertEqual(v.turns[t1]["state"], "failed")
        self.assertEqual(v.turns[t1]["error"], "it broke")
        self.assertEqual(v.turns[t2]["state"], "cancelled")
        self.assertEqual([m["text"] for m in v.messages], ["a", "b"])  # no reply inserted
        self.assertEqual(v.last_seq, 2)
        self.assertEqual(self.log.session_id("alpha"), None)

    def test_end_turn_of_a_turn_of_another_process_works(self):
        mid = self.log.add_message("you", "hi")
        child = mp.Process(target=_claim_and_exit, args=("main", mid, "alpha"))
        child.start()
        child.join(timeout=30)
        self.assertEqual(child.exitcode, 0)
        (turn_id,) = self.log.view().turns
        self.log.end_turn(turn_id, "done", text="late reply")  # a window finishing what the other started
        v = self.log.view()
        self.assertEqual(v.turns[turn_id]["state"], "done")
        self.assertEqual(v.messages[-1]["id"], turn_id)
        self.assertEqual(v.messages[-1]["text"], "late reply")

    def test_ending_a_turn_that_is_not_running_raises(self):
        mid = self.log.add_message("you", "hi")
        tid = self.log.claim_turn("alpha", mid)
        self.log.end_turn(tid, "done", text="ok")
        self.assert_chatlog_error(lambda: self.log.end_turn(tid, "done", text="again"))
        self.assert_chatlog_error(lambda: self.log.end_turn(tid, "failed", error="x"))
        self.assert_chatlog_error(lambda: self.log.end_turn(tid, "cancelled"))
        self.assertEqual(self.log.view().turns[tid]["state"], "done")


class InterruptedTest(Base):
    def test_a_turn_claimed_by_a_child_that_exited_is_interrupted(self):
        mid = self.log.add_message("you", "hi")
        child = mp.Process(target=_claim_and_exit, args=("main", mid, "alpha"))
        child.start()
        child.join(timeout=30)
        self.assertEqual(child.exitcode, 0)
        v = self.log.view()
        (turn_id,) = v.turns
        self.assertEqual(v.turns[turn_id]["state"], "running")
        self.assertEqual(v.interrupted, frozenset({turn_id}))
        # the turn is still endable (for example by a window that cancels it)
        self.log.end_turn(turn_id, "cancelled")
        self.assertEqual(self.log.view().interrupted, frozenset())

    def test_a_turn_whose_stored_start_time_is_altered_is_interrupted(self):
        mid = self.log.add_message("you", "hi")
        tid = self.log.claim_turn("alpha", mid)
        self.assertEqual(self.log.view().interrupted, frozenset())
        conn = self.raw()
        conn.execute("UPDATE turns SET start_time = start_time + 1 WHERE id=?", (tid,))
        conn.commit()
        conn.close()
        self.assertEqual(self.log.view().interrupted, frozenset({tid}))  # the pid was "reused"

    def test_a_turn_claimed_by_a_zombie_process_is_interrupted(self):
        mid = self.log.add_message("you", "hi")
        child = mp.Process(target=_claim_and_exit, args=("main", mid, "alpha"))
        child.start()
        # wait until the child is a zombie (state Z) without reaping it: is_alive() and join() would
        deadline = time.time() + 30
        while time.time() < deadline:
            raw = Path(f"/proc/{child.pid}/stat").read_bytes()
            if raw.rsplit(b")", 1)[1].split()[0] == b"Z":
                break
            time.sleep(0.01)
        else:
            child.join(timeout=30)
            self.fail("the child never reached the zombie state")
        try:
            v = self.log.view()
            (turn_id,) = v.turns
            self.assertEqual(v.turns[turn_id]["state"], "running")
            self.assertEqual(v.interrupted, frozenset({turn_id}))  # a zombie is gone
        finally:
            child.join(timeout=30)  # reap even when an assertion above fails
        self.assertEqual(child.exitcode, 0)
        self.assertEqual(self.log.view().interrupted, frozenset({turn_id}))  # reaped: the file is gone


class AtomicityTest(Base):
    def test_end_turn_done_commits_the_turn_and_the_reply_together(self):
        mid = self.log.add_message("you", "hi")
        tid = self.log.claim_turn("alpha", mid)
        conn = self.raw()
        conn.execute("CREATE TRIGGER boom BEFORE INSERT ON messages FOR EACH ROW "
                     "BEGIN SELECT RAISE(ABORT, 'test'); END")
        conn.commit()
        conn.close()
        with self.assertRaises(chatlog.ChatLogError) as ctx:
            self.log.end_turn(tid, "done", text="reply", session_id="s1")
        self.assertIn("test", str(ctx.exception))
        self.assertIsInstance(ctx.exception.__cause__, sqlite3.Error)  # the sqlite3 error is chained
        v = self.log.view()
        self.assertEqual(v.turns[tid]["state"], "running")  # rolled back
        self.assertIsNone(v.turns[tid]["ended"])
        self.assertIsNone(v.turns[tid]["session_id"])
        self.assertEqual([m["text"] for m in v.messages], ["hi"])  # no reply
        conn = self.raw()
        conn.execute("DROP TRIGGER boom")
        conn.commit()
        conn.close()
        self.log.end_turn(tid, "done", text="reply")  # it works once the trigger is gone
        self.assertEqual(self.log.view().turns[tid]["state"], "done")


class ViewCommitTest(Base):
    def test_a_failed_commit_of_the_view_is_a_chained_chatlog_error(self):
        # view() reads in one BEGIN ... COMMIT and a sqlite3 error must surface as a chained
        # ChatLogError: it must not be swallowed, leaving view() to return anyway
        self.log.add_message("you", "one")
        real_connect = sqlite3.connect

        class commit_blocked:
            """A pass-through over a real connection that refuses COMMIT (test fault)."""
            def __init__(self, conn):
                object.__setattr__(self, "_conn", conn)
                object.__setattr__(self, "_execute", conn.execute)

            def execute(self, sql, *args, **kwargs):
                if sql == "COMMIT":
                    raise sqlite3.OperationalError("commit denied (test fault)")
                return self._execute(sql, *args, **kwargs)

            def __getattr__(self, name):
                return getattr(self._conn, name)

            def __setattr__(self, name, value):
                setattr(self._conn, name, value)

        def connect_failing_commit(*args, **kwargs):
            return commit_blocked(real_connect(*args, **kwargs))

        with mock.patch.object(chatlog.sqlite3, "connect", connect_failing_commit):
            with self.assertRaises(chatlog.ChatLogError) as ctx:
                self.log.view()
        self.assertIn("commit denied (test fault)", str(ctx.exception))
        self.assertIsInstance(ctx.exception.__cause__, sqlite3.Error)
        self.assertEqual(self.log.view().last_seq, 1)  # the database itself is still usable


class InvalidArgumentsTest(Base):
    def test_invalid_arguments_are_rejected_before_the_database_is_opened(self):
        # validation happens before any connection: the database file must not even be created
        self.assertFalse(self.db.is_file())
        with self.assertRaises(chatlog.ChatLogError):
            self.log.add_message("Alice", "x")
        with self.assertRaises(chatlog.ChatLogError):
            self.log.claim_turn("Alpha", "m")
        with self.assertRaises(chatlog.ChatLogError):
            self.log.end_turn("t", "running")
        with self.assertRaises(chatlog.ChatLogError):
            self.log.session_id("Alpha")
        with self.assertRaises(chatlog.ChatLogError):
            self.log.claim_turn("you", "m")
        with self.assertRaises(chatlog.ChatLogError):
            self.log.session_id("you")
        self.assertFalse(self.db.is_file())

    def test_conversation_names(self):
        for bad in ("Main", "-main", "main x", "", "m" * 41, 42, None):
            with self.assertRaises(chatlog.ChatLogError, msg=repr(bad)):
                chatlog.ChatLog(bad)
        chatlog.ChatLog("a")  # one character
        chatlog.ChatLog("0a-9")
        chatlog.ChatLog("a" * 40)

    def test_add_message_arguments(self):
        mid = self.log.add_message("you", "hello")
        before = self.snapshot()
        for author in ("Alice", "a_b", "0bot", "a" * 25, "", 42):  # a bot name starts with a letter
            self.assert_chatlog_error(lambda a=author: self.log.add_message(a, "x"))
        for text in ("", 42, None):
            self.assert_chatlog_error(lambda t=text: self.log.add_message("you", t))
        self.assert_chatlog_error(lambda: self.log.add_message("you", "x", reply_to="no-such-id"))
        self.assert_chatlog_error(lambda: self.log.add_message("you", "x", reply_to=42))
        self.assertEqual(self.snapshot(), before)
        self.assertIsNotNone(self.log.add_message("you", "ok", reply_to=mid))  # a valid reply still works

    def test_claim_turn_arguments(self):
        mid = self.log.add_message("you", "hi")
        other = chatlog.ChatLog("other")
        omid = other.add_message("you", "hi there")
        before = self.snapshot()
        for bot in ("Alpha", "a_b", "a" * 25, "", 42, None):
            self.assert_chatlog_error(lambda b=bot: self.log.claim_turn(b, mid))
        self.assert_chatlog_error(lambda: self.log.claim_turn("alpha", "no-such-message"))
        self.assert_chatlog_error(lambda: self.log.claim_turn("alpha", omid))  # another conversation
        self.assert_chatlog_error(lambda: self.log.claim_turn("alpha", 42))
        self.assertEqual(self.snapshot(), before)

    def test_end_turn_arguments(self):
        mid = self.log.add_message("you", "hi")
        tid = self.log.claim_turn("alpha", mid)
        before = self.snapshot()
        for state in ("running", "bogus", "Done", None, 42):
            self.assert_chatlog_error(lambda s=state: self.log.end_turn(tid, s))
        self.assert_chatlog_error(lambda: self.log.end_turn(tid, "done"))  # done without text
        self.assert_chatlog_error(lambda: self.log.end_turn(tid, "done", text="x", error="e"))
        self.assert_chatlog_error(lambda: self.log.end_turn(tid, "done", text=""))
        self.assert_chatlog_error(lambda: self.log.end_turn(tid, "done", text=42))
        self.assert_chatlog_error(lambda: self.log.end_turn(tid, "failed"))  # failed without error
        self.assert_chatlog_error(lambda: self.log.end_turn(tid, "failed", error="e", text="x"))
        self.assert_chatlog_error(lambda: self.log.end_turn(tid, "failed", error=""))
        self.assert_chatlog_error(lambda: self.log.end_turn(tid, "failed", error=42))  # error must be a string
        self.assert_chatlog_error(lambda: self.log.end_turn(tid, "cancelled", text="x"))
        self.assert_chatlog_error(lambda: self.log.end_turn(tid, "cancelled", error="x"))
        self.assert_chatlog_error(lambda: self.log.end_turn(tid, "done", text="x", session_id=42))
        self.assert_chatlog_error(lambda: self.log.end_turn("no-such-turn", "done", text="x"))
        self.assert_chatlog_error(lambda: self.log.end_turn(42, "done", text="x"))
        self.assertEqual(self.snapshot(), before)  # still running, nothing written
        self.assertEqual(self.log.view().turns[tid]["state"], "running")

    def test_ending_a_turn_of_another_conversation_raises(self):
        mid = self.log.add_message("you", "hi")
        tid = self.log.claim_turn("alpha", mid)
        with self.assertRaises(chatlog.ChatLogError):
            chatlog.ChatLog("other").end_turn(tid, "cancelled")
        self.assertEqual(self.log.view().turns[tid]["state"], "running")

    def test_session_id_arguments(self):
        for bad in ("Alpha", "a_b", "a" * 25, "", 42, None):
            self.assert_chatlog_error(lambda b=bad: self.log.session_id(b))
        self.assertIsNone(self.log.session_id("alpha"))  # valid bot, no turns: None, not an error

    def test_ids_with_unpaired_surrogates_raise_chatlog_error(self):
        # Such an id can never exist in the log (SQLite stores UTF-8), so it is an unknown id:
        # ChatLogError, not the UnicodeEncodeError that binding it would raise
        bad = "a\ud800b"
        mid = self.log.add_message("you", "hi")
        before = self.snapshot()
        for call in (lambda: self.log.add_message("you", "x", reply_to=bad),
                     lambda: self.log.claim_turn("alpha", bad),
                     lambda: self.log.end_turn(bad, "cancelled")):
            with self.assertRaises(chatlog.ChatLogError) as ctx:
                call()
            self.assertIs(type(ctx.exception), chatlog.ChatLogError)  # not a ValueError of another kind
        self.assertEqual(self.snapshot(), before)
        self.assertIsNotNone(self.log.add_message("you", "ok", reply_to=mid))  # valid ids are untouched


class ProcessIdentityTest(Base):
    def test_a_stat_file_that_cannot_be_read_or_parsed_is_not_interrupted(self):
        # permission and parse errors count as "not gone": we cannot tell, so the turn stays running
        mid = self.log.add_message("you", "hi")
        tid = self.log.claim_turn("alpha", mid)
        pid = os.getpid()
        # a permission error reading the stat file: we cannot tell, so the turn is not gone
        with mock.patch.object(Path, "read_bytes", side_effect=PermissionError("read denied (test fault)")):
            self.assertFalse(chatlog._process_is_gone(pid, 12345))  # permission error: not gone
        # no ")" at all, and a record with fewer than the 20 fields after it: both are parse errors
        for raw in (b"no closing paren", b")(S) 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19"):
            with mock.patch.object(Path, "read_bytes", return_value=raw):
                self.assertFalse(chatlog._process_is_gone(pid, 12345))  # parse error: not gone
        zombie = b"(c) Z " + b" ".join(b"%d" % i for i in range(1, 20))  # state Z, 20 fields after ")"
        with mock.patch.object(Path, "read_bytes", return_value=zombie):
            self.assertTrue(chatlog._process_is_gone(pid, 12345))  # a readable zombie is still gone
        self.assertEqual(self.log.view().interrupted, frozenset())


class LockingTest(Base):
    def _start_holder(self, hold_s):
        ready, go = mp.Event(), mp.Event()
        holder = mp.Process(target=_hold_lock, args=(str(self.db), ready, hold_s, go))
        holder.start()
        self.assertTrue(ready.wait(timeout=30))
        return holder, go

    def test_a_writer_waits_for_a_lock_held_by_another_process(self):
        self.log.add_message("you", "before the lock")  # an existing version-1 chat.db
        holder, go = self._start_holder(2)
        t0 = time.monotonic()
        go.set()  # the holder's countdown starts after t0: it releases the lock no earlier than t0 + 2 s
        self.log.add_message("you", "after the lock")
        elapsed = time.monotonic() - t0
        holder.join(timeout=30)
        self.assertGreaterEqual(elapsed, 1.5)  # it waited: the lock blocks even the setup's user_version read
        self.assertEqual([m["text"] for m in self.log.view().messages], ["before the lock", "after the lock"])
        self.assertEqual(holder.exitcode, 0)

    def test_the_busy_timeout_is_the_tunable(self):
        self.log.add_message("you", "before the lock")
        tunables.learn("chatlog_busy_timeout_s", 1, "test", samples=5)  # in the temp facts dir
        holder, go = self._start_holder(4)
        t0 = time.monotonic()
        go.set()
        with self.assertRaises(chatlog.ChatLogError):
            self.log.add_message("you", "during the lock")
        elapsed = time.monotonic() - t0
        holder.join(timeout=30)
        self.assertGreaterEqual(elapsed, 0.5)  # it waited about the learned 1 s: not 0 ...
        self.assertLessEqual(elapsed, 3.5)  # ... and not the starting 60 s
        self.assertEqual(holder.exitcode, 0)
        self.assertEqual(len(self.log.view().messages), 1)

    def test_the_journal_mode_is_not_changed(self):
        def mode(path):
            conn = sqlite3.connect(str(path))  # a fresh connection, opened after ChatLog's call returned
            try:
                return conn.execute("PRAGMA journal_mode").fetchone()[0]
            finally:
                conn.close()

        # (a) a new file is created in SQLite's default rollback-journal mode
        self.assertFalse(self.db.exists())
        self.log.add_message("you", "new file")
        self.assertEqual(mode(self.db), "delete")

        # (b) an existing file keeps its persistent mode (WAL), schema not yet created
        with tempfile.TemporaryDirectory() as other:
            db = Path(other) / "chat.db"
            conn = sqlite3.connect(str(db))
            self.assertEqual(conn.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            conn.close()
            with mock.patch.dict(os.environ, {"AGEHA_STATE_DIR": other}):
                log = chatlog.ChatLog()
                log.add_message("you", "wal file")
                self.assertEqual(mode(db), "wal")
                self.assertEqual([m["text"] for m in log.view().messages], ["wal file"])

        # (c) the module never issues the pragma
        self.assertNotIn("journal_mode", Path(chatlog.__file__).read_text().lower())


if __name__ == "__main__":
    unittest.main()
