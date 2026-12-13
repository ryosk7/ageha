"""The chat log: messages and bot turns on SQLite, shared by several windows and kept across crashes.

The same conversation may be open in two Rex panes at once (every pane's program runs on this one machine),
and a window may close or crash in the middle of a bot's reply. This module is the store only; nothing uses
it yet. SQLite provides atomic transactions, locking between processes and crash recovery; this module adds
none of its own (no file locks, no fsync, no repair).

The database is <state dir>/chat.db, the state dir being $AGEHA_STATE_DIR or ~/.local/state/ageha (created
if missing). Every call opens its own connection (PRAGMA foreign_keys=ON, synchronous=FULL, rollback
journal) and closes it again. Writes run in one BEGIN IMMEDIATE ... COMMIT (rolled back on any error);
view() reads in one BEGIN ... COMMIT so it sees one state. Schema version 1, in PRAGMA user_version.

Ids are checked to be str before the database is opened (and, since SQLite stores UTF-8, to be
UTF-8-encodable: a str with an unpaired surrogate could never be stored, so it is an unknown id,
and must fail as ChatLogError, not as the UnicodeEncodeError that binding it would raise).
"""

from __future__ import annotations

import os
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from agentkit import tunables

SCHEMA_VERSION = 1
RUNNING, DONE, FAILED, CANCELLED = "running", "done", "failed", "cancelled"
END_STATES = (DONE, FAILED, CANCELLED)

CONVERSATION_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
BOT_RE = re.compile(r"[a-z][a-z0-9-]{0,23}")

_SCHEMA = (
    "CREATE TABLE messages (seq INTEGER PRIMARY KEY, conversation TEXT NOT NULL, id TEXT NOT NULL UNIQUE, "
    "author TEXT NOT NULL, text TEXT NOT NULL, reply_to TEXT REFERENCES messages(id), ts REAL NOT NULL)",
    "CREATE TABLE turns (id TEXT PRIMARY KEY, conversation TEXT NOT NULL, bot TEXT NOT NULL, "
    "for_message TEXT NOT NULL REFERENCES messages(id), state TEXT NOT NULL "
    "CHECK (state IN ('running','done','failed','cancelled')), pid INTEGER NOT NULL, start_time INTEGER NOT NULL, "
    "session_id TEXT, error TEXT, started REAL NOT NULL, ended REAL, UNIQUE (for_message, bot))",
)

class ChatLogError(Exception):
    """Every error of this module: invalid arguments, unknown ids, and (chained) sqlite3 errors."""


def state_dir() -> Path:
    """The state dir, resolved on the call so a test can point AGEHA_STATE_DIR at a temp dir."""
    return Path(os.environ.get("AGEHA_STATE_DIR") or Path.home() / ".local/state/ageha")


def _check_conversation(conversation) -> None:
    if not isinstance(conversation, str) or not CONVERSATION_RE.fullmatch(conversation):
        raise ChatLogError(f"conversation must match [a-z0-9][a-z0-9-]{{0,39}}, got {conversation!r}")


def _check_bot(bot) -> None:
    if not isinstance(bot, str) or bot == "you" or not BOT_RE.fullmatch(bot):
        raise ChatLogError(f"bot name must match [a-z][a-z0-9-]{{0,23}} and not be 'you', got {bot!r}")


def _check_author(author) -> None:
    if not isinstance(author, str) or not (author == "you" or BOT_RE.fullmatch(author)):
        raise ChatLogError(f"author must be 'you' or a bot name, got {author!r}")


def _check_text(value, what) -> None:
    if not isinstance(value, str) or not value:
        raise ChatLogError(f"{what} must be a non-empty string, got {value!r}")


def _check_session_id(session_id) -> None:
    if session_id is not None and not isinstance(session_id, str):
        raise ChatLogError(f"session_id must be a string or None, got {session_id!r}")


def _check_id(value: str, what: str) -> None:
    """An id must be bindable to SQLite: a str with an unpaired surrogate is not UTF-8-encodable,
    so it can never exist in the log and binding it would raise UnicodeEncodeError, not the
    ChatLogError an unknown id gets. Checked before the database is opened."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ChatLogError(f"{what} is not a valid id: {value!r}") from None


def _stat_fields(raw: bytes) -> list[bytes] | None:
    """The fields of a /proc/<pid>/stat record after the last ')', or None when they cannot be
    parsed. The record is kept as bytes: the process name may contain arbitrary bytes."""
    try:
        fields = raw.rsplit(b")", 1)[1].split()
    except IndexError:
        return None
    return fields if len(fields) >= 20 else None


def _start_time(pid: int) -> int | None:
    """The process's start time (field 22 of /proc/<pid>/stat), or None when it cannot be read or parsed."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_bytes()
    except OSError:
        return None
    fields = _stat_fields(raw)
    if fields is None:
        return None
    try:
        return int(fields[19])
    except ValueError:
        return None


def _process_is_gone(pid: int, start_time: int) -> bool:
    """Whether a running turn's process is gone: the /proc/<pid>/stat file is missing, the state is Z
    (zombie), or the start time differs (the pid was reused). A file that cannot be read or parsed counts
    as not gone."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_bytes()
    except FileNotFoundError:
        return True
    except OSError:
        return False  # permission or other error: we cannot tell
    fields = _stat_fields(raw)
    if fields is None:
        return False  # parse error: we cannot tell
    if fields[0] == b"Z":
        return True
    try:
        return int(fields[19]) != start_time
    except ValueError:
        return False  # parse error: we cannot tell


@dataclass(frozen=True)
class View:
    messages: tuple[dict, ...]  # dicts id/author/text/reply_to/ts, in seq order
    turns: dict[str, dict]      # turn id -> the whole row
    interrupted: frozenset[str]  # ids of running turns whose process is gone
    last_seq: int               # largest seq in this conversation, 0 when none


class ChatLog:
    """One conversation of the shared chat database; several processes may use the same file at once."""

    def __init__(self, conversation: str = "main"):
        _check_conversation(conversation)
        self._conversation = conversation
        self._path = state_dir() / "chat.db"

    def _connect(self) -> sqlite3.Connection:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # read on every connect, so a learned value takes effect on the next connection (D-0044)
        timeout = tunables.value("chatlog_busy_timeout_s")
        conn = sqlite3.connect(str(self._path), timeout=timeout, isolation_level=None)
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA synchronous=FULL")
        except sqlite3.Error:
            conn.close()
            raise
        conn.row_factory = sqlite3.Row
        return conn

    def _schema_ready(self, conn: sqlite3.Connection) -> None:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version == SCHEMA_VERSION:
            return
        if version != 0:
            raise ChatLogError(f"unsupported chatlog schema version {version}")
        conn.execute("BEGIN IMMEDIATE")
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                for stmt in _SCHEMA:
                    conn.execute(stmt)
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            elif version != SCHEMA_VERSION:
                raise ChatLogError(f"unsupported chatlog schema version {version}")
            conn.execute("COMMIT")
        except BaseException:
            self._end_transaction(conn, "ROLLBACK")
            raise

    @staticmethod
    def _end_transaction(conn: sqlite3.Connection, statement: str) -> None:
        """Runs COMMIT or ROLLBACK only while a transaction is still active (SQLite may have ended it
        already, e.g. after a RAISE(ROLLBACK)); a failure of the end itself must not mask the error that
        is being propagated."""
        if conn.in_transaction:
            try:
                conn.execute(statement)
            except sqlite3.Error:
                pass  # best effort: the original error is the one that matters

    @contextmanager
    def _connection(self):
        """A fresh connection with the schema ready, closed on the way out even when setup fails;
        sqlite3 errors become ChatLogError (chained)."""
        try:
            conn = self._connect()
        except sqlite3.Error as e:
            raise ChatLogError(str(e)) from e
        try:
            self._schema_ready(conn)
        except BaseException as e:
            conn.close()
            if isinstance(e, sqlite3.Error):
                raise ChatLogError(str(e)) from e
            raise
        try:
            yield conn
        except sqlite3.Error as e:
            raise ChatLogError(str(e)) from e
        finally:
            conn.close()

    def _transact(self, fn) -> object:
        """Runs fn(conn) in one BEGIN IMMEDIATE ... COMMIT, rolling back on any error."""
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                result = fn(conn)
                conn.execute("COMMIT")
            except BaseException:
                self._end_transaction(conn, "ROLLBACK")
                raise
            return result

    def add_message(self, author: str, text: str, reply_to: str | None = None) -> str:
        """Inserts a message with a new id and returns it."""
        _check_author(author)
        _check_text(text, "text")
        if reply_to is not None:
            if not isinstance(reply_to, str):
                raise ChatLogError(f"reply_to must be a message id or None, got {reply_to!r}")
            _check_id(reply_to, "reply_to")

        def run(conn) -> str:
            if reply_to is not None:
                row = conn.execute("SELECT 1 FROM messages WHERE id=? AND conversation=?",
                                   (reply_to, self._conversation)).fetchone()
                if row is None:
                    raise ChatLogError(f"no message {reply_to!r} in conversation {self._conversation!r}")
            mid = uuid.uuid4().hex
            conn.execute("INSERT INTO messages (id, conversation, author, text, reply_to, ts) "
                         "VALUES (?,?,?,?,?,?)", (mid, self._conversation, author, text, reply_to, time.time()))
            return mid

        return self._transact(run)

    def claim_turn(self, bot: str, message_id: str) -> str | None:
        """Starts a running turn of bot for message_id (this process's pid and start time) and returns its id,
        or None when that message already has a turn for that bot in any state (a bot never answers one
        message twice). The check and the insert are one BEGIN IMMEDIATE, so racing claimers serialize."""
        _check_bot(bot)
        if not isinstance(message_id, str):
            raise ChatLogError(f"message_id must be a message id, got {message_id!r}")
        _check_id(message_id, "message_id")

        def run(conn) -> str | None:
            row = conn.execute("SELECT 1 FROM messages WHERE id=? AND conversation=?",
                               (message_id, self._conversation)).fetchone()
            if row is None:
                raise ChatLogError(f"no message {message_id!r} in conversation {self._conversation!r}")
            taken = conn.execute("SELECT 1 FROM turns WHERE for_message=? AND bot=?",
                                 (message_id, bot)).fetchone()
            if taken is not None:
                return None
            start_time = _start_time(os.getpid())
            if start_time is None:
                raise ChatLogError("could not read this process's start time from /proc")
            tid = uuid.uuid4().hex
            conn.execute("INSERT INTO turns (id, conversation, bot, for_message, state, pid, start_time, "
                         "started) VALUES (?,?,?,?,?,?,?,?)",
                         (tid, self._conversation, bot, message_id, RUNNING, os.getpid(), start_time,
                          time.time()))
            return tid

        return self._transact(run)

    def end_turn(self, turn_id: str, state: str, *, text: str | None = None,
                 error: str | None = None, session_id: str | None = None) -> None:
        """Ends a running turn (any process may, so another window can cancel it). done also inserts the
        reply as a message (id = the turn id, author = the bot, reply_to = the turn's message) in the same
        transaction, so a reply and its turn commit together or not at all."""
        if state not in END_STATES:
            raise ChatLogError(f"state must be one of {', '.join(END_STATES)}, got {state!r}")
        _check_session_id(session_id)
        if state == DONE:
            _check_text(text, "text")
            if error is not None:
                raise ChatLogError("a done turn takes text, not an error")
        elif state == FAILED:
            if text is not None:
                raise ChatLogError("a failed turn takes an error, not text")
            _check_text(error, "error")
        elif text is not None or error is not None:
            raise ChatLogError("a cancelled turn takes neither text nor error")
        if not isinstance(turn_id, str):
            raise ChatLogError(f"turn_id must be a turn id, got {turn_id!r}")
        _check_id(turn_id, "turn_id")

        def run(conn) -> None:
            row = conn.execute("SELECT state, conversation, bot, for_message FROM turns WHERE id=?",
                               (turn_id,)).fetchone()
            if row is None or row["conversation"] != self._conversation:
                raise ChatLogError(f"no turn {turn_id!r} in conversation {self._conversation!r}")
            if row["state"] != RUNNING:
                raise ChatLogError(f"turn {turn_id!r} is {row['state']}, not running")
            conn.execute("UPDATE turns SET state=?, error=?, session_id=?, ended=? WHERE id=?",
                         (state, error, session_id, time.time(), turn_id))
            if state == DONE:
                conn.execute("INSERT INTO messages (id, conversation, author, text, reply_to, ts) "
                             "VALUES (?,?,?,?,?,?)",
                             (turn_id, self._conversation, row["bot"], text, row["for_message"],
                              time.time()))

        self._transact(run)

    def view(self) -> View:
        """The conversation as of one moment: all messages (in seq order), all turns, the running turns whose
        process is gone, and the largest seq (0 when there are no messages)."""
        with self._connection() as conn:
            conn.execute("BEGIN")
            try:
                msgs = conn.execute("SELECT id, author, text, reply_to, ts FROM messages WHERE conversation=? "
                                    "ORDER BY seq", (self._conversation,)).fetchall()
                turns = conn.execute("SELECT id, conversation, bot, for_message, state, pid, start_time, "
                                     "session_id, error, started, ended FROM turns WHERE conversation=?",
                                     (self._conversation,)).fetchall()
                last_seq = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM messages WHERE conversation=?",
                                        (self._conversation,)).fetchone()[0]
                conn.execute("COMMIT")  # its failure is the error: it is not masked, but surfaced
            except BaseException:
                self._end_transaction(conn, "ROLLBACK")  # best effort: the COMMIT error is the one that matters
                raise
            return View(messages=tuple(dict(m) for m in msgs),
                        turns={t["id"]: dict(t) for t in turns},
                        interrupted=frozenset(t["id"] for t in turns
                                              if t["state"] == RUNNING and _process_is_gone(t["pid"], t["start_time"])),
                        last_seq=last_seq)

    def session_id(self, bot: str) -> str | None:
        """The session_id to resume bot from: the one of its done turn whose reply message has the highest seq
        among those with a session_id. Covers this conversation only."""
        _check_bot(bot)
        with self._connection() as conn:
            row = conn.execute("SELECT t.session_id FROM turns t JOIN messages m ON m.id = t.id "
                               "WHERE t.conversation=? AND t.bot=? AND t.state='done' AND t.session_id IS NOT NULL "
                               "ORDER BY m.seq DESC LIMIT 1", (self._conversation, bot)).fetchone()
            return row["session_id"] if row is not None else None
