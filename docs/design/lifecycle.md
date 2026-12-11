# Task lifecycle v6: owners resolve stops inside the task

Status: design, 2026-12-11 (D-0045). Synthesised from three independent proposals (Claude, Codex, Antigravity,
briefed blind on the same measurements) and aggregated by evidence.

## Why

Measured 2026-12-10..11 (72 tasks): 32 ended at the spec review (`contract_rejected`), 14 merged. One spec took
17 tasks: 15 contract rejections, then `max_rounds`, then a resume that lost its branch (the work survived only
as `final.patch`). Each reviewer pass found 1-7 new blocking issues the previous pass had not mentioned.

The root cause is structural. `decide.OWNERS` already names who resolves each stop (architect, chief, person),
but the owners are labels: every stop ends the task, and the work waits until someone starts a new task. Every
constraint in the harness is written as such a stop, so every constraint costs a whole restart.

## Principles

1. **A stop is a transition, not an end.** When the owner of a stop is not the person, the owner acts inside
   the same task (same id, branch, worktree, record) and the task goes on. The task ends only when merged,
   discarded by the person, or paused for a decision only the person can make.
2. **The spec is versioned inside the task.** `spec.md` is revision 1; every amendment is a new revision
   (`spec-r2.md`, ...) recorded with the findings it answers. Nothing about an earlier revision is deleted.
3. **Convergence, not counts.** A loop (spec repair or implementation rounds) continues while each pass resolves
   at least one open finding, and stops when a pass resolves none or a revision repeats an earlier one
   (oscillation; matching findings by kind and criterion wrongly stopped different issues on one criterion). A
   wide runaway rail bounds the rest until the tunables learn it. No fixed number of passes or rounds.
4. **Findings are grounded and narrowing.** A blocking finding quotes the spec text it is about, verbatim
   (checked mechanically). After the first pass, a new blocking finding must quote text that the last
   amendment added or changed; anything else becomes advice. So repair passes narrow instead of re-scanning.
5. **The architect cannot move the goal.** An amendment keeps the title, the Goal, the declared Guarantees and
   the Must-not list (checked mechanically: those sections may only gain text). The architect may answer a
   finding by clarifying, by adding acceptance, or by declaring a case out of scope; the reviewer judges that.
6. **Every number is a starting value** (D-0044). Fixed only: the safety boundaries.
7. **Work is never lost.** A predecessor task is retired only after its successor has its own branch with the
   work on it; no path deletes a branch that holds unmerged work.

## Owners and what they do

| Stop | Owner | Action inside the task |
|---|---|---|
| contract findings | architect | amend the spec (new revision), re-review the findings |
| consult, spec_conflict, intent | architect | amend the spec; the implementer continues in the same worktree |
| missing dependency / environment | chief | run the deterministic setup repair (`ageha setup`, pinned deps only), then rerun the phase |
| timeout, agent_error, interrupted | chief | retry, or another eligible model; then split |
| not_fixed, oscillation | chief | split the work or change the implementer; if neither helps, pause for the person |
| approval of protected files, ledger, secrets | person | unchanged: only the person |

The architect and chief are model roles chosen like every role (traits, pins: D-0007). A model never plays
the reviewer of its own amendment (independence is kept by the cast).

## Safety boundaries (fixed)

- Only the person approves merges of what produces verdicts (`policy.py`, `.agent-policy.json`) and changes
  the decision ledger. Approval binds to the reviewed candidate; if repair changes it after approval, approval
  is asked again.
- Secrets and private (P-) entries never reach the repository, specs, prompts to task agents, or traces.
- Verification (`make verify`) stays the evidence for advancing; it is never weakened to pass.

## Tunables (replaces fixed constants)

One registry (`agentkit/tunables.py`): name, starting value, what measures it, safety rail (min/max). Learned
values live on the machine (`tunables.json` in the facts dir, `~/.local/state/ageha/facts`, with an append-only
`tunables.jsonl` audit of every change and its evidence) and move only after a minimum number of samples, never
past the rail. Code reads a value where it is used (`tunables.value(name)`), so a learned one takes effect on the
next read. A test (tests/test_tunables.py) fails when a module adds a module-level numeric constant outside the
registry; numbers that do not shape the work (screen, file formats, transport, the gates' own parameters, which
change only with the person) are listed there with their reason. Numbers written inline in a call (a
`timeout=10` on a local command) are not seen by the lint yet. First entries: rounds ceiling (a runaway rail, not a
stop rule), agent and verify timeouts, extra-review trigger, chat context window, redesign budget.

## Order of work (roadmap `lifecycle`)

1. **S1 Spec repair inside the task**: contract findings go to the architect in the same task; grounded,
   narrowing findings with stable ids; the lost-work bug is fixed. (Largest measured waste.)
2. **S2 Design stops answered inside the task**: consult/spec_conflict/intent amend the spec and the
   implementer continues (environment repair and retries moved to S5).
3. **S3 Rounds by convergence**: no fixed round limit; oscillation detection; a cost rail.
4. **S4 Tunables**: the registry, local learned values with audit and rails, the constant lint.

Then roadmap `adaptive` (concurrency, learning the tunables, the optimizer on a schedule) builds on S4.
`pipeline-graph` S5 (stops route to their owner) is done by S2 in the current runner; the graph steps map these
transitions onto LangGraph nodes afterwards (Codex's advice: change the behaviour first, then the engine).

## How we know it worked

Per goal (not per task id): number of task ids, orchestrator restarts, time to an accepted spec, model calls and
tokens, and spec conflicts found later in implementation. Measured from the event log before and after S1.
Codex's caution applies: counts of tasks do not by themselves show savings in time or spend.
