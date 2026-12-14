"""The task pipeline as a LangGraph StateGraph with a per-task SQLite checkpointer (D-0043).

Step S1 (roadmap pipeline-graph/S1): the outer phases of a task run as nodes in one graph.
Step S2 (roadmap pipeline-graph/S2): one round is split into the nodes implement, verify, intent, review and
decide; the edges, not a loop, say what follows what:
  START -> prepare -> implement -> verify -> intent -> review -> decide -> finish -> END
  (on contract rejection: prepare -> END; a round that goes on to the next one: -> implement; a round that
  ends the task's rounds: -> finish)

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
from typing import TYPE_CHECKING, Any, Literal, TypedDict

if TYPE_CHECKING:
    from langchain_core.runnables import RunnableConfig

from . import fit, langgraph_env, registry, spec as specmod, store, task as taskmod, tunables
from .store import Task

langgraph_env.disable_langsmith()

from langgraph.checkpoint.sqlite import SqliteSaver  # noqa: E402
from langgraph.graph import END, START, StateGraph  # noqa: E402


# What a round node's part returned: None (on to the round's next part), RoundEnd(result=None) (the next
# round) or RoundEnd(result=r) (the rounds end with r).
Step = Literal["next_part", "next_round", "end"]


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
    step: Step
    round: dict  # task.round_values after the last round node (pipeline-graph/S3)
    budget: int | None
    brief: str | None
    context: str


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
    round: taskmod.RoundState | None = None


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
    # budget, brief and context into the state too (pipeline-graph/S3): a task interrupted before its first
    # round starts its continued implement with them, taken from the checkpoint
    return {"outcome": "ready", "conflicts": conflicts, "budget": budget, "brief": brief, "context": context}


def _step_update(ended: taskmod.RoundEnd | None) -> dict:
    if ended is None:
        return {"step": "next_part"}
    if ended.result is None:
        return {"step": "next_round"}
    return {"step": "end", **ended.result}


def _node_implement(state: TaskState, config: RunnableConfig) -> dict:
    rt = _runtime(config)
    if rt.round is None:
        t = store.load(state["task_id"])
        rt.task = t
        spec = specmod.parse((t.dir / "spec.md").read_text())
        rt.round = taskmod._round_start(
            t, spec, rt.repo, rt.scratch, rt.models, rt.cast, rt.resume_from,
            rt.budget, rt.brief, rt.context, list(state.get("conflicts") or ()),
        )
    return {**_step_update(taskmod._round_implement(rt.round)), "round": taskmod.round_values(rt.round)}


def _round_node(part: Callable[[taskmod.RoundState], taskmod.RoundEnd | None]) -> Callable[..., dict]:
    def node(state: TaskState, config: RunnableConfig) -> dict:
        rs = _runtime(config).round
        return {**_step_update(part(rs)), "round": taskmod.round_values(rs)}
    return node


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
        return "implement"
    if outcome == "contract_rejected":
        return END
    raise ValueError(f"unexpected prepare outcome: {outcome!r}")


# Each round node's edges: the steps its `_round_*` function can return, and the node each leads to. A step
# the function cannot return has no edge (`_round_review` only returns None; `_round_decide` always ends the
# round).
ROUND_EDGES: dict[str, dict[str, str]] = {
    "implement": {"next_part": "verify", "next_round": "implement", "end": "finish"},
    "verify": {"next_part": "intent", "next_round": "implement", "end": "finish"},
    "intent": {"next_part": "review", "next_round": "implement", "end": "finish"},
    "review": {"next_part": "decide"},
    "decide": {"next_round": "implement", "end": "finish"},
}

ROUND_NODES: dict[str, Callable[..., dict]] = {
    "implement": _node_implement,
    "verify": _round_node(taskmod._round_verify),
    "intent": _round_node(taskmod._round_intent),
    "review": _round_node(taskmod._round_review),
    "decide": _round_node(taskmod._round_decide),
}


def _step_router(node: str) -> Callable[[TaskState], str]:
    row = ROUND_EDGES[node]

    def route(state: TaskState) -> str:
        step = state.get("step")
        if step in row:
            return step
        raise ValueError(f"unexpected step after {node}: {step!r}")
    return route


ROUND_ROUTES: dict[str, Callable[[TaskState], str]] = {node: _step_router(node) for node in ROUND_EDGES}


def build(checkpointer):
    """Compile the pipeline StateGraph with the given checkpointer."""
    langgraph_env.disable_langsmith()
    g = StateGraph(TaskState)
    g.add_node("prepare", _node_prepare)
    for name, node in ROUND_NODES.items():
        g.add_node(name, node)
    g.add_node("finish", _node_finish)
    g.add_edge(START, "prepare")
    g.add_conditional_edges("prepare", _route_after_prepare, {"implement": "implement", END: END})
    for name, row in ROUND_EDGES.items():
        g.add_conditional_edges(name, ROUND_ROUTES[name], row)
    g.add_edge("finish", END)
    return g.compile(checkpointer=checkpointer)


def run_task(rt: Runtime, db_path: Path, continue_: bool = False) -> dict:
    """Run one task through the compiled StateGraph with its per-task SQLite checkpointer.

    With continue_, resume a task whose run process died (pipeline-graph/S3): the budget, brief, context and
    round come back out of the checkpoint's values and the run starts from the checkpoint's next node, so
    finished agent calls are never paid for twice. `{"exit_code": None}` when there is nothing to continue."""
    with open_saver(db_path) as saver:
        if rt.on_start is None:
            rt.on_start = saver.mark_started
        app = build(saver)
        # every legitimate run fits: each round node once a round, up to the round rail's top value of rounds per
        # spec revision and the redesign rail's top value of redesigns, plus prepare, finish and one spare
        rounds = tunables.REGISTRY["round_rail"].rail[1] * (tunables.REGISTRY["redesign_rail"].rail[1] + 1)
        config = {"configurable": {"thread_id": rt.task.id, "runtime": rt},
                  "recursion_limit": len(ROUND_NODES) * rounds + 3}
        if not continue_:
            initial: TaskState = {"task_id": rt.task.id, "resumed_from": rt.task.resumed_from}
            return app.invoke(initial, config, durability="sync")
        snap = app.get_state(config)
        # an empty next (no checkpoint yet) or one naming a node this graph does not have (a checkpoint from an
        # earlier graph shape) is nothing to continue: the caller falls back to a new task
        node_names = {"prepare", *ROUND_NODES, "finish"}
        if not snap.next or not all(name in node_names for name in snap.next):
            return {"exit_code": None}
        values = snap.values
        if "budget" in values:
            rt.budget = values["budget"]
        if "brief" in values:
            rt.brief = values["brief"]
        if "context" in values:
            rt.context = values["context"]
        if values.get("round") is not None:
            spec = specmod.parse((rt.task.dir / "spec.md").read_text())
            rt.round = taskmod.round_from_values(rt.task, spec, rt.repo, rt.scratch, rt.models, rt.cast,
                                                 rt.resume_from, values["round"])
        return app.invoke(None, config, durability="sync")
