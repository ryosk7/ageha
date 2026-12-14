---
name: process
goal: A goal given to ageha ends merged without the failure modes seen on 2026-12-10, and without drifting from the person's decisions (docs/decisions, D-0034, D-0036).
---
Failure modes this roadmap removes: specs that could not be met as written ran 3 rounds; an over-specified
spec never converged; reviewers blocked on letter-only deviations; a resumed task restarted review from
scratch; a task too large for an hour timed out twice; stopped tasks waited for a person to notice; and
decisions of the person were dropped or changed because they lived only in a conversation and no role was
given them.

Rules that keep it moving (chief): a settled design changes only on new evidence from implementation,
review or measurement. Budgets: at most 1 redesign per step and 3 per roadmap (a redesign is a further task
on a step after one that implemented and did not merge). When spent, chief cuts scope explicitly or asks the
person.

## Steps

### S1: The builder can stop and consult
status: done
pr: 12
purpose: A typed `consult` stop (kind, evidence, proposal) lets the implementer hand a spec problem back
  instead of working around it.

### S2: Interim manual routing
status: done
purpose: Until routing exists, the orchestrator answers consults by hand and gets a design review of every
  spec before running it.

### S3: The judge blocks only on guarantees
status: done
pr: 14
purpose: Specs list their guarantees; a blocking spec finding must name the guarantee it breaks, so
  letter-only deviations stop blocking.

### S4: The decision ledger reaches every role
status: done
purpose: The person's decisions are kept in docs/decisions and given, with the roadmap step, to the
  implementer and every reviewer; a spec or change that contradicts a decision is a reason to stop.

### S5: Intent first: an internal PR, reviewed for purpose before code
status: done
purpose: Each task is an internal PR (goal, step purpose, decisions, spec, consults, verification); an
  intent review asks whether it is the right change for the step before the code review runs, and the same
  record becomes the pull request description and the approval screen.

### S6: A design gate before implementation
status: done
purpose: The contract review also checks the spec against the decisions and the step's purpose, so
  conflicts are caught before any code is written.

### S7: Every stop has an owner
status: done
purpose: Each stop reason names who acts next (architect, chief or the person) and what to do, so nothing
  waits for someone to notice.

### S8: Redesign budgets are enforced
status: done
purpose: A step that has used its redesign budget cannot be run again until chief records a decision to
  cut scope or ask the person, so review and redesign cannot loop forever.

### S9: A resumed task keeps the narrowed review
status: done
purpose: Resuming with the same spec and base carries the latest reviewed head and open findings, so
  review converges instead of restarting.

### S10: Queue and recovery
status: done
pr: 48
purpose: The next step starts when one ends, within each endpoint's learned capacity (roadmap models).
  Picking up stopped steps without waiting for a person moved to the manager (team/S2, D-0050).

### S11: Short task ids
status: done
pr: 68
purpose: The person names a task by a short id like a git short hash; every command that takes a task id
  accepts it, and what the person reads shows it first (D-0059).

### S12: Spec review converges by cutting
status: todo
purpose: A spec passes contract review in few passes: the architect cuts before it adds, a blocking
  contract issue needs a scenario a real caller produces, and the purpose check asks whether the task moves its
  step forward (D-0060).
