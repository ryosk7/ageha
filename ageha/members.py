"""Calling one model for a structured answer (council member or judge). Plain Python, no LangGraph.

Each member answers in its own scratch git directory (some CLIs want one); prompts go on stdin or as the
attached -p= value, never as a separate argv word. Failures are returned as strings, never raised, so one
unavailable model cannot sink a council.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

from agentkit import fit, runtimes, text
from agentkit.registry import Model

CLAIM = {"type": "object", "additionalProperties": False,
         "required": ["claim", "evidence", "confidence", "how_to_verify"],
         "properties": {"claim": {"type": "string"}, "evidence": {"type": "string"},
                        "confidence": {"type": "number"}, "how_to_verify": {"type": "string"}}}
ANSWER_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["answer", "claims"],
                 "properties": {"answer": {"type": "string"}, "claims": {"type": "array", "items": CLAIM}}}
DISPUTE = {"type": "object", "additionalProperties": False, "required": ["point", "positions", "what_would_settle_it"],
           "properties": {"point": {"type": "string"}, "positions": {"type": "string"},
                          "what_would_settle_it": {"type": "string"}}}
VERDICT_SCHEMA = {"type": "object", "additionalProperties": False,
                  "required": ["decision", "agreed", "disputed", "confidence"],
                  "properties": {"decision": {"type": "string"},
                                 "agreed": {"type": "array", "items": {"type": "string"}},
                                 "disputed": {"type": "array", "items": DISPUTE},
                                 "confidence": {"type": "number"}}}

MEMBER_ROLE = """You are one member of a council of independent agents from different vendors. Answer the question on
your own; you will not see the other answers. Give your answer and the claims it rests on. For every claim give
evidence you actually have (a source, a measurement, a file:line, a command and its output) or say "none",
a confidence between 0 and 1, and how someone could verify it. Do not edit files outside the scratch directory."""

JUDGE_ROLE = """You aggregate a council's independent answers (labelled A, B, C ...; the vendors are hidden and the
order is random). Decide by evidence, not by votes: a claim backed by verifiable evidence outweighs several
unsupported ones, and agreement alone proves nothing (correlated models share blind spots). List what all answers
support, and every material disagreement with what would settle it. Change nothing; answer in the given schema."""


def _valid_answer(d) -> bool:
    return isinstance(d, dict) and isinstance(d.get("answer"), str) and isinstance(d.get("claims"), list)


def ask(model: Model, prompt: str, schema: dict, log_dir: Path) -> dict | str:
    """Structured output from `model`, or an error string (one unavailable model cannot sink a council)."""
    log_dir.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f"ageha-{model.name}-"))
    log = log_dir / f"{model.name}.txt"
    try:
        subprocess.run(["git", "init", "-q", str(work)], check=True, capture_output=True)
        s = fit.settings(model, "council")
        reply = runtimes.call(model, runtimes.Request(prompt, work, log, schema=schema, access="read", web=True,
                                                      thinking_budget=s.thinking_budget, timeout_s=s.timeout_s))
        if not isinstance(reply.structured, dict):
            return f"{model.name} returned no structured output; see {log}"
        return reply.structured
    except (runtimes.AgentError, subprocess.CalledProcessError, OSError) as e:
        return f"{type(e).__name__}: {e}"
    finally:
        shutil.rmtree(work, ignore_errors=True)


def member_prompt(question: str, context: str) -> str:
    return f"{MEMBER_ROLE}\n\nQUESTION:\n{question}\n" + (f"\nCONTEXT:\n{context}\n" if context else "")


def judge_prompt(question: str, answers: dict[str, dict], order: list[str]) -> str:
    """Answers anonymized and in the given (random) order: the judge must not weigh vendors."""
    lang = text.language()
    parts = [JUDGE_ROLE, f"The user reads decision, agreed and disputed: write them in the language with code {lang}.",
             "", f"QUESTION:\n{question}", ""]
    for label, name in zip("ABCDEFGH", order):
        parts.append(f"ANSWER {label}:\n{json.dumps(answers[name], ensure_ascii=False, indent=1)}\n")
    return "\n".join(parts)
