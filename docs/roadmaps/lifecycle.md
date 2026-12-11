---
name: lifecycle
goal: A stop that someone other than the person can resolve is resolved inside the task by its owner, so work flows without restarts and no constraint is fixed except the safety boundaries (D-0045, D-0044; design docs/design/lifecycle.md).
---
## Steps

### S1: Spec repair inside the task
status: done
pr: 23
purpose: Contract findings go to the architect, who amends the spec as a new revision in the same task; findings
  are grounded (verbatim quotes, checked) and narrowing (later passes block only on amended text); the loop runs
  while each pass resolves something; a predecessor is retired only after its successor holds the work.

### S2: Stops routed to their owner
status: todo
purpose: consult, spec_conflict and intent amend the spec and the implementer continues in the same worktree;
  a missing dependency runs the deterministic setup repair; transient failures retry or move to another model;
  only the person's decisions pause the task.

### S3: Rounds by convergence
status: todo
purpose: Implementation rounds continue while findings get fixed, stop on no progress or oscillation, with a
  cost rail instead of a fixed round count.

### S4: Tunables
status: todo
purpose: Every runtime-shaping number is a registered starting value with a safety rail; learned values live on
  the machine with an audit of each change and its evidence; a test rejects new fixed constants.
