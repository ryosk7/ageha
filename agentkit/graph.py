"""The task pipeline as a LangGraph StateGraph with a per-task SQLite checkpointer (D-0043).

Step S1 (roadmap pipeline-graph/S1): the outer phases of a task run as nodes in one graph.
Step S2 (roadmap pipeline-graph/S2): one round is split into the nodes implement, verify, intent, review and
decide; the edges, not a loop, say what follows what:
  START -> prepare -> implement -> verify -> intent -> review -> decide -> finish -> END
  (on contract rejection: prepare -> END; a round that goes on to the next one: -> implement; a round that
  ends the task's rounds: -> finish)
Step S4 (roadmap pipeline-graph/S4): a task the policy holds for the person waits after `finish` as an
interrupt in `await_human`; only `task.approve` (after its human check) resumes it, to merge:
  finish -> await_human (interrupt; resumed by `task.approve`) -> END

The graph state holds only plain JSON-serialisable data; non-serialisable runtime objects (paths,
models, cast, live Task reference) travel through `config["configurable"]["runtime"]` and never enter
the checkpoint. LangSmith tracing is forced off before LangGraph is imported; Langfuse stays the tracer.
"""

from __future__ import annotations

import contextlib
import hmac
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
from langgraph.types import Command, interrupt  # noqa: E402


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


def _route_after_finish(state: TaskState) -> str:
    """A task the policy holds for the person (needs_human with human reasons) waits in `await_human`."""
    t = store.load(state["task_id"])
    if t.status is taskmod.Status.NEEDS_HUMAN and t.human_reasons:
        return "await_human"
    return END


def _node_await_human(state: TaskState) -> dict:
    """The task waits here as an interrupt until `task.approve` resumes it with the token it wrote for this
    approval; then the merge runs as an approved one. Reads only the graph state and the resume value.

    The token proves that the `task.approve` code path ran, not that a person acted: any process of the same
    user could write the token file. That a human approves rests on `human.human_terminal()` in `task.approve`,
    which comes before the token is written; the token only keeps other code paths from resuming by mistake."""
    t = store.load(state["task_id"])
    value = interrupt({"task": t.id, "reasons": t.human_reasons})
    token_file = t.dir / taskmod.APPROVAL_TOKEN
    expected = token_file.read_text() if token_file.is_file() else ""
    given = value.get("token") if isinstance(value, dict) else None
    if not expected or not isinstance(given, str) or not hmac.compare_digest(given, expected):
        raise taskmod.GateFailure("resumed without a human approval")
    spec = specmod.parse((t.dir / "spec.md").read_text())
    return {"exit_code": taskmod._finalize(t, spec, approved_by_human=True, report=bool(value.get("report", True)))}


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
    g.add_node("await_human", _node_await_human)
    g.add_edge(START, "prepare")
    g.add_conditional_edges("prepare", _route_after_prepare, {"implement": "implement", END: END})
    for name, row in ROUND_EDGES.items():
        g.add_conditional_edges(name, ROUND_ROUTES[name], row)
    g.add_conditional_edges("finish", _route_after_finish, {"await_human": "await_human", END: END})
    g.add_edge("await_human", END)
    return g.compile(checkpointer=checkpointer)


def _thread(t: Task) -> dict:
    return {"configurable": {"thread_id": t.id}}


def pending_approval(t: Task) -> bool:
    """Whether the task's checkpoint waits in `await_human` (an approval not yet resumed, or one that failed)."""
    db = t.dir / "graph.sqlite"
    if not db.is_file():  # a task from before the graph: opening the saver would create the file
        return False
    with open_saver(db) as saver:
        return "await_human" in build(saver).get_state(_thread(t)).next


def resume_approval(t: Task, value: dict) -> dict:
    """Resume the task's `await_human` interrupt with `value` (only `task.approve` calls this). No signal handling
    and no stop mapping: an error raised during the merge propagates to the caller, and the interrupt stays."""
    with open_saver(t.dir / "graph.sqlite") as saver:
        app, cfg = build(saver), _thread(t)
        if any(task.name == "await_human" and task.error for task in app.get_state(cfg).tasks):
            # an earlier approval failed inside the node: LangGraph keeps that approval's resume value with the
            # task and would hand it to the node again. The wait starts over from a fresh checkpoint after
            # `finish`, so this approval's value is the one the node gets.
            app.update_state(cfg, None, as_node="finish")
            app.invoke(None, cfg, durability="sync")
        return app.invoke(Command(resume=value), cfg, durability="sync")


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
        if "await_human" in snap.next:  # waits for the person: only `task.approve` resumes it, never a continue
            return {"exit_code": taskmod.EXIT[taskmod.Status.NEEDS_HUMAN]}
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
