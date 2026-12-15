---
name: adaptive
goal: Everything that shapes how work runs is tuned continuously from measurements instead of fixed by hand, so ageha stays efficient as models, machines and work change (D-0044, D-0037, D-0008, D-0033).
---
## Steps

### S1: Concurrency follows capacity
status: todo
purpose: How many tasks and model calls run at once is decided from each endpoint's measured capacity and
  rate limits (models S3), and independent tasks are queued and started in parallel by themselves (process
  S10); no one-at-a-time rule remains.

### S2: Limits learned from history
status: done
pr: 111
purpose: Round limits, agent and verify timeouts, task size and the extra-review trigger start from today's
  values and move with the record (whether findings still fall, how long similar work took), each change
  logged with its evidence.

### S3: The optimizer runs by itself
status: done
pr: 112
purpose: The optimizer runs on a schedule, measures, and proposes or applies tuning with evidence: small
  changes within bounds apply by themselves and can be rolled back; changes to gates or traits go to the
  person.

### S4: The process is measured too
status: done
pr: 110
purpose: Spec rejections, rounds per task, rework and waiting time are measured, and chief's own way of
  working (spec pre-checks, parallel planning) is tuned from them.
