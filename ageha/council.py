"""ageha council: independent answers from agents of different vendors, aggregated by evidence (LangGraph).

  ageha council "QUESTION" [--context FILE ...] [--members NAME,NAME] [--private]
  ageha council --resume ID          continue an interrupted council (finished members are not asked again)

Members: by default the best model of every family that can answer (agentkit/fit.py); --private keeps only
models whose data stays on this machine. Flow: dispatch -> one `member` node per model, in parallel (Send) ->
`judge` (the best judge by traits; answers anonymized and shuffled).
Checkpoints: ~/.local/state/ageha/council.db (SqliteSaver), thread = council id, so a crash or Ctrl-C mid-way
resumes where it stopped. Why: independent answers plus evidence-weighted aggregation beat multi-round debate,
whose gains are mostly voting and which drifts toward conformity (docs/ARCHITECTURE.md). Members with egress
send the question and context to their vendor: give them non-secret material only, or use --private.
Runs with the venv from `ageha setup` (LangGraph); the `ageha` launcher re-executes with it.
"""

from __future__ import annotations

import argparse
import json
import operator
import os
import random
import sys
import time
from pathlib import Path
from typing import Annotated, TypedDict

from agentkit import fit, langgraph_env, registry, store
from agentkit.text import say

from . import members as M

langgraph_env.disable_langsmith()

STATE = Path(os.environ.get("AGEHA_STATE_DIR") or Path.home() / ".local/state/ageha")


class CouncilState(TypedDict, total=False):
    id: str
    question: str
    context: str
    members: list[str]
    answers: Annotated[dict, operator.or_]   # parallel members merge their entries
    verdict: dict | str
    order: list[str]


def _member(state: dict) -> dict:
    name = state["name"]
    result = M.ask(registry.get(name), M.member_prompt(state["question"], state.get("context", "")), M.ANSWER_SCHEMA,
                   STATE / "councils" / state["id"])
    if isinstance(result, dict) and not M._valid_answer(result):
        result = f"{name} answered outside the schema"
    return {"answers": {name: result}}


def _judge(state: CouncilState) -> dict:
    good = {n: a for n, a in state["answers"].items() if isinstance(a, dict)}
    if not good:
        return {"verdict": "no member could answer: " + "; ".join(f"{n}: {a}" for n, a in state["answers"].items())}
    order = sorted(good)
    random.Random(state["id"]).shuffle(order)  # deterministic per council, so a resumed judge sees the same order
    verdict = M.ask(fit.judge("judge", registry.load()), M.judge_prompt(state["question"], good, order), M.VERDICT_SCHEMA,
                    STATE / "councils" / state["id"] / "judge")
    return {"verdict": verdict, "order": order}


def build(checkpointer):
    langgraph_env.disable_langsmith()
    from langgraph.graph import END, START, StateGraph
    from langgraph.types import Send

    g = StateGraph(CouncilState)
    g.add_node("member", _member)
    g.add_node("judge", _judge)
    g.add_conditional_edges(START, lambda s: [Send("member", {"name": n, "id": s["id"], "question": s["question"],
                                                              "context": s.get("context", "")})
                                             for n in s["members"]], ["member"])
    g.add_edge("member", "judge")
    g.add_edge("judge", END)
    return g.compile(checkpointer=checkpointer)


def run(question: str | None, context: str, names: list[str], resume: str | None) -> dict:
    langgraph_env.disable_langsmith()
    from langgraph.checkpoint.sqlite import SqliteSaver

    STATE.mkdir(parents=True, exist_ok=True)
    with SqliteSaver.from_conn_string(str(STATE / "council.db")) as saver:
        graph = build(saver)
        if resume:
            config = {"configurable": {"thread_id": resume}}
            out = graph.invoke(None, config)
            cid = resume
        else:
            cid = store.new_id(question[:40], reserve=False) + f"-{os.getpid()}"
            config = {"configurable": {"thread_id": cid}}
            out = graph.invoke({"id": cid, "question": question, "context": context, "members": names,
                                "answers": {}}, config)
    record = {"id": cid, "question": out.get("question"), "members": out.get("members"),
              "answers": out.get("answers"), "order": out.get("order"), "verdict": out.get("verdict"),
              "finished": time.time()}
    d = STATE / "councils" / cid
    d.mkdir(parents=True, exist_ok=True)
    (d / "result.json").write_text(json.dumps(record, ensure_ascii=False, indent=1))
    return record


def render(record: dict) -> str:
    v = record["verdict"]
    lines = [say("Council {id}", id=record["id"]), say("Members: {names}", names=", ".join(record.get("members") or []))]
    for name, a in (record.get("answers") or {}).items():
        if isinstance(a, str):
            lines.append("  " + say("{name}: no answer ({error})", name=name, error=a[:160]))
    if isinstance(v, str):
        lines.append(say("No verdict: {error}", error=v[:400]))
        return "\n".join(lines)
    lines += ["", say("Verdict (confidence {confidence}):", confidence=v.get("confidence")), v.get("decision", "")]
    if v.get("agreed"):
        lines += ["", say("Agreed by all:")] + [f"  - {x}" for x in v["agreed"]]
    if v.get("disputed"):
        lines += ["", say("Disputed (what would settle it):")]
        lines += ["  - " + say("{point}: {positions} ({settle})", point=d["point"], positions=d["positions"],
                                settle=d["what_would_settle_it"]) for d in v["disputed"]]
    lines.append("\n" + say("Record: {path}", path=STATE / "councils" / record["id"] / "result.json"))
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="ageha council", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("question", nargs="?")
    ap.add_argument("--context", type=Path, action="append", default=[])
    ap.add_argument("--members", help="comma separated (default: every agent with the council role)")
    ap.add_argument("--private", action="store_true", help="only models whose data stays on this machine")
    ap.add_argument("--resume")
    a = ap.parse_args(argv)
    if not a.question and not a.resume:
        ap.error("a question or --resume ID is required")
    if a.members:
        names = [n.strip() for n in a.members.split(",") if n.strip()]
    else:
        names = [m.name for m in fit.council(registry.load(), private=a.private)]
    if not names and not a.resume:
        print(say("No model can join the council (with --private, only models whose data stays local are eligible)."),
              file=sys.stderr)
        return 2
    context = "\n\n".join(f"--- {p}\n{p.read_text()}" for p in a.context)
    print(render(run(a.question, context, names, a.resume)))
    return 0
