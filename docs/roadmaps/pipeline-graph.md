---
name: pipeline-graph
goal: The task pipeline runs on LangGraph with a SQLite checkpoint per task, so a task resumes where it stopped, its stops route to their owner inside the graph, and parallel work is one graph, without changing what the person sees or approves (D-0043, D-0015, D-0030, D-0034).
---
## Steps

### S1: Graph runner, same behaviour
status: done
pr: 33
purpose: `ageha run` drives the existing phases (context, contract, rounds, finalize) as nodes of one
  StateGraph with a SqliteSaver per task, under the `ageha setup` venv, with LangSmith tracing forced off and
  Langfuse still the tracer. Nothing a person or a test sees changes: every existing test and eval passes as it
  is. Built on top of the approval module (chat/S1), after it merges.

### S2: The round as nodes
status: done
pr: 56
purpose: One round is split into nodes (implement, verify, intent, review, decide) with typed edges, so the
  graph, not nested code, says what follows what; stops stay the typed stops of today.

### S3: Resume from the checkpoint
status: done
pr: 85
purpose: A task whose process died (crash, reboot, a killed tab) continues from its last finished node with
  `ageha resume ID`, and stale tasks are resumed or cleaned up by themselves (D-0030, D-0032); finished agent
  calls are never paid for twice.

### S4: Approval as an interrupt
status: done
pr: 107
purpose: A task that needs the person waits as a graph interrupt; the approval module (only a human, from the
  chat or `ageha approve`) resumes it. Approval stays human-only, and nothing else can resume it.

### S5: Stops route to their owner
status: done
note: the behaviour is built first in the current runner by lifecycle/S2 (docs/design/lifecycle.md); this step
  maps those transitions onto graph nodes. Done: consult, intent and spec_conflict are redesigned inside the
  round nodes within the redesign budget, and a long implement call gets the mentor (agentkit/task.py).
purpose: A stop whose owner is chief or architect (consult, intent, spec_conflict, timeouts) goes to that role
  inside the graph, within the redesign budget, instead of ending the task and waiting to be noticed; a
  decision that is the person's still stops and asks (D-0015, D-0034).

### S6: Parallel work in one graph
status: todo
purpose: Extra reviewers and `ageha compete` candidates fan out with Send and join in the graph, within each
  endpoint's capacity (D-0033, models roadmap).
