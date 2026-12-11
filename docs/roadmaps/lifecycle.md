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

### S2: Design stops answered inside the task
status: done
pr: 26
purpose: consult, spec_conflict and intent go to the architect, the amendment passes the contract review, and
  the implementer continues in the same worktree; only what the architect cannot answer stops the task.

### S3: Rounds by convergence
status: done
pr: 28
purpose: Implementation rounds continue while findings get fixed, stop on no progress or oscillation, with a
  cost rail instead of a fixed round count.

### S4: Tunables
status: done
pr: 32
purpose: Every runtime-shaping number is a registered starting value with a safety rail; learned values live on
  the machine with an audit of each change and its evidence; a test rejects new fixed constants.

### S5: Environment and transient failures recover inside the task
status: done
pr: 31
purpose: A missing dependency runs the deterministic setup repair and the phase reruns; transient model
  failures retry or move to another eligible model; only the person's decisions pause the task.
