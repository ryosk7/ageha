"""Append-only event log: the single source of facts about tasks (task.json is a display copy).

~/.local/state/agent-task/events.db, table events(task_id, seq, ts, type, payload JSON).
Decisions (agentkit.decide) are pure functions of these events. Writes never fail a task: a broken
log is reported on stderr and the pipeline carries on (the log is evidence, not control flow).
"""

from __future__ import annotations

import json
import sqlite3
import sys
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from . import store

TYPES = frozenset({
    "task_started", "context_loaded", "contract_reviewed", "contract_pinned", "spec_amended", "spec_amendment_refused", "spec_refused", "redesign", "model_unavailable", "environment_repaired", "dependencies_installed", "dependencies_skipped", "implemented", "verified", "reviewed", "decided",
    "consulted", "intent_reviewed", "budget_override", "step", "stopped", "continued", "carried", "merged", "needs_human", "approved", "discarded", "synced", "imported",
    "queued", "dequeued", "mentored", "mentor_failed", "managed", "substituted",
    "merge_started", "merge_failed", "reverted", "issue",
})

SCHEMA = """CREATE TABLE IF NOT EXISTS events (
    task_id TEXT NOT NULL, seq INTEGER NOT NULL, ts REAL NOT NULL, type TEXT NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY (task_id, seq))"""


@dataclass(frozen=True)
class Event:
    task_id: str
    seq: int
    ts: float
    type: str
    payload: dict


def db_path() -> Path:
    return store.ROOT / "events.db"


def _connect() -> sqlite3.Connection:
    store.ROOT.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path(), timeout=30, isolation_level=None)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute(SCHEMA)
    return con


def append(task_id: str, type_: str, **payload) -> None:
    if type_ not in TYPES:
        raise ValueError(f"unknown event type {type_!r}")
    try:
        with closing(_connect()) as con:
            con.execute("BEGIN IMMEDIATE")
            seq = con.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM events WHERE task_id = ?", (task_id,)).fetchone()[0]
            con.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?)",
                        (task_id, seq, time.time(), type_, json.dumps(payload, ensure_ascii=False, default=str)))
            con.execute("COMMIT")
    except sqlite3.Error as e:
        print(f"[agent-task] warning: event log write failed ({type_}): {e}", file=sys.stderr)


def for_task(task_id: str) -> list[Event]:
    if not db_path().is_file():
        return []
    with closing(_connect()) as con:
        rows = con.execute("SELECT task_id, seq, ts, type, payload FROM events WHERE task_id = ? ORDER BY seq",
                           (task_id,)).fetchall()
    return [Event(r[0], r[1], r[2], r[3], json.loads(r[4])) for r in rows]


def task_ids() -> list[str]:
    if not db_path().is_file():
        return []
    with closing(_connect()) as con:
        return [r[0] for r in con.execute("SELECT DISTINCT task_id FROM events ORDER BY task_id")]


def import_legacy() -> int:
    """One `imported` event per task that has a task.json but no events (tasks from before the log). Idempotent."""
    known = set(task_ids())
    n = 0
    for t in store.all_tasks():
        if t.id in known:
            continue
        append(t.id, "imported", status=t.status.value, title=t.title, repo=t.repo, mode=t.mode,
               rounds=t.rounds, contract=t.contract, message=t.message, created=t.created, updated=t.updated)
        n += 1
    return n


def chief_record() -> dict:
    """chief's own record (roadmap team/S5): tasks whose contract review sent the spec back, and specs refused
    for their size or for more than one stage (`spec_refused`, and `spec_amendment_refused` by its `kinds`;
    an event without `kinds` counts in neither)."""
    out = {"sent_back": 0, "too_big": 0, "multi_stage": 0}
    if not db_path().is_file():
        return out
    with closing(_connect()) as con:
        rows = con.execute("SELECT task_id, type, payload FROM events WHERE type IN "
                           "('contract_reviewed', 'spec_refused', 'spec_amendment_refused')").fetchall()
    sent_back = set()
    for task_id, type_, raw in rows:
        payload = json.loads(raw)
        if type_ == "contract_reviewed":
            if payload.get("agree") is False:
                sent_back.add(task_id)
            continue
        kinds = payload.get("kinds") or []
        out["too_big"] += "guarantees" in kinds or "lines" in kinds
        out["multi_stage"] += "stages" in kinds
    out["sent_back"] = len(sent_back)
    return out
