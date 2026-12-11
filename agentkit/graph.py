"""The task pipeline as a LangGraph StateGraph with a per-task SQLite checkpointer (D-0043).

Step S1 (roadmap pipeline-graph/S1): the outer phases of a task run as three nodes in one graph:
  START -> prepare -> rounds -> finish -> END
  (on contract rejection: prepare -> END)

The graph state holds only plain JSON-serialisable data; non-serialisable runtime objects (paths,
models, cast, live Task reference) travel through `config["configurable"]["runtime"]` and never enter
the checkpoint. LangSmith tracing is forced off before LangGraph is imported; Langfuse stays the tracer.
"""

from __future__ import annotations

import contextlib
import sqlite3
import sys
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict

if TYPE_CHECKING:
    from langchain_core.runnables import RunnableConfig

from . import fit, langgraph_env, registry, spec as specmod, store, task as taskmod
from .store import Task

langgraph_env.disable_langsmith()

from langgraph.checkpoint.sqlite import SqliteSaver  # noqa: E402
from langgraph.graph import END, START, StateGraph  # noqa: E402


class TaskState(TypedDict, total=False):
    task_id: str
    resumed_from: str | None
    conflicts: list[str]
    outcome: str
    stop_reason: str | None
    stop_status: str | None
    stop_message: str | None
    exit_code: int | None
    resume_task_id: str | None


@dataclass
class Runtime:
    """Non-serialisable run inputs passed via runnable config (never checkpointed)."""
    task: Task
    repo: Path
    start: str
    scratch: Path
    models: dict[str, registry.Model]
    cast: fit.Team
    resume_from: Task | None = None
    budget: int | None = None
    brief: str | None = None
    context: str = ""
    on_start: Callable[[], None] | None = None


class TolerantSaver(SqliteSaver):
    """SqliteSaver that fails fast before the first node and degrades to a single stderr warning after."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        super().__init__(conn)
        self._started = False
        self._warned = False

    def mark_started(self) -> None:
        self._started = True

    def _warn_once(self, err: BaseException) -> None:
        if not self._warned:
            self._warned = True
            print(f"[agent-task] checkpoint not saved: {err}", file=sys.stderr, flush=True)

    def put(self, config, checkpoint, metadata, new_versions):
        try:
            return super().put(config, checkpoint, metadata, new_versions)
        except (sqlite3.Error, OSError) as e:
            if not self._started:
                raise
            self._warn_once(e)
            return {
                "configurable": {
                    "thread_id": config["configurable"]["thread_id"],
                    "checkpoint_ns": config["configurable"]["checkpoint_ns"],
                    "checkpoint_id": checkpoint["id"],
                }
            }

    def put_writes(self, config, writes: Sequence[tuple[str, Any]], task_id: str, task_path: str = "") -> None:
        try:
            super().put_writes(config, writes, task_id, task_path)
        except (sqlite3.Error, OSError) as e:
            if not self._started:
                raise
            self._warn_once(e)


@contextlib.contextmanager
def open_saver(db_path: Path) -> Iterator[TolerantSaver]:
    """Open and initialize the task's SQLite checkpointer before any node runs."""
    langgraph_env.disable_langsmith()
    with TolerantSaver.from_conn_string(str(db_path)) as saver:
        saver.setup()
        yield saver


def _runtime(config: RunnableConfig) -> Runtime:
    return config["configurable"]["runtime"]


def _node_prepare(state: TaskState, config: RunnableConfig) -> dict:
    rt = _runtime(config)
    if rt.on_start is not None:
        rt.on_start()
    t = store.load(state["task_id"])
    rt.task = t
    spec = specmod.parse((t.dir / "spec.md").read_text())
    budget, brief, context, conflicts, stopped = taskmod._prepare_phase(
        t, spec, rt.repo, rt.start, rt.scratch, rt.cast, rt.resume_from,
    )
    rt.budget, rt.brief, rt.context = budget, brief, context
    if stopped is not None:
        return {"outcome": "contract_rejected", "exit_code": stopped}
    return {"outcome": "ready", "conflicts": conflicts}


def _node_rounds(state: TaskState, config: RunnableConfig) -> dict:
    rt = _runtime(config)
    t = store.load(state["task_id"])
    rt.task = t
    spec = specmod.parse((t.dir / "spec.md").read_text())
    return taskmod._rounds_phase(
        t, spec, rt.repo, rt.scratch, rt.models, rt.cast, rt.resume_from,
        rt.budget, rt.brief, rt.context, list(state.get("conflicts") or ()),
    )


def _node_finish(state: TaskState, config: RunnableConfig) -> dict:
    rt = _runtime(config)
    t = store.load(state["task_id"])
    rt.task = t
    spec = specmod.parse((t.dir / "spec.md").read_text())
    return taskmod._finish_phase(
        t, spec, state["outcome"],
        state.get("stop_reason"), state.get("stop_status"), state.get("stop_message"),
    )


def _route_after_prepare(state: TaskState) -> str:
    outcome = state.get("outcome")
    if outcome == "ready":
        return "rounds"
    if outcome == "contract_rejected":
        return END
    raise ValueError(f"unexpected prepare outcome: {outcome!r}")


def _route_after_rounds(state: TaskState) -> str:
    if state.get("outcome") in ("merge", "hold", "stop"):
        return "finish"
    raise ValueError(f"unexpected rounds outcome: {state.get('outcome')!r}")


def build(checkpointer):
    """Compile the pipeline StateGraph with the given checkpointer."""
    langgraph_env.disable_langsmith()
    g = StateGraph(TaskState)
    g.add_node("prepare", _node_prepare)
    g.add_node("rounds", _node_rounds)
    g.add_node("finish", _node_finish)
    g.add_edge(START, "prepare")
    g.add_conditional_edges("prepare", _route_after_prepare, {"rounds": "rounds", END: END})
    g.add_conditional_edges("rounds", _route_after_rounds, {"finish": "finish"})
    g.add_edge("finish", END)
    return g.compile(checkpointer=checkpointer)


def run_task(rt: Runtime, db_path: Path) -> dict:
    """Run one task through the compiled StateGraph with its per-task SQLite checkpointer."""
    with open_saver(db_path) as saver:
        if rt.on_start is None:
            rt.on_start = saver.mark_started
        app = build(saver)
        initial: TaskState = {"task_id": rt.task.id, "resumed_from": rt.task.resumed_from}
        config = {"configurable": {"thread_id": rt.task.id, "runtime": rt}}
        return app.invoke(initial, config, durability="sync")
