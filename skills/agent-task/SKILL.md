---
name: agent-task
description: How the orchestrator (claude) delegates code changes in a git repository to the implementer model through the ageha pipeline (`ageha run`, formerly agent-task) - writing the spec (front matter title/allowed_paths, Goal, Input domain, Out of scope), running it, reading typed stops, and handling each exit code (merged, contract_rejected, escalated, needs_human, error). Use whenever code inside a git repository must change.
---

# Delegating through ageha

Who implements and who reviews is decided from the models' traits by `agentkit/fit.py` (the implementer: a cheap
model that handles tools well; the reviewers: a strong model of another lineage that shares none of the
implementer's assumptions, plus yet another lineage for risky changes). Whether to merge is decided by scripts
(`~/.config/agents/agentkit/`; the design is `docs/ARCHITECTURE.md`).
Files other than documentation in a git repository cannot be edited directly with Edit / Write (hook
`delegate_gate.py`). Do not work around it with the shell. Do not hand implementation to Agent-tool subagents
either: they run inside your session, out of the person's sight. `agent-task` is the old name of `ageha` and works
the same way.

## Steps

1. **Research and design**: find the requirements, the existing code and what the change touches; settle the design.
   First read the person's decisions (`docs/decisions`, the ledger; given at every session start by
   hooks/decisions_notice.py) for the areas the change touches, and the roadmap it belongs to (`docs/roadmaps`).
   Never contradict a decision; an open question is the person's to answer. If the design needs a change of
   scope or of a decision, ask the person first and record the answer as a new decision file the same turn.
   Give every design reviewer you consult (another vendor's CLI, a subagent) the relevant repository ledger
   entries and the step's purpose as fixed constraints: a reviewer that does not know them proposes what the
   person ruled out. Personal entries (P-, in ~/.config/ageha/decisions) never go into specs, briefs, reviewer
   prompts or repository files; state the constraint itself if a task needs it (a spec citing P-NNNN is refused).
2. **Shared direction**: `AGENTS.md` at the repository root (written by a person, at most 80 lines) is given
   to the implementer and every reviewer, every time. In a repository without one, propose writing it first.
3. **The spec**: Markdown outside the repository (the scratchpad, for example). The front matter is required.
   ```
   ---
   title: a one-line summary (becomes the squash commit's title)
   allowed_paths:      # globs of files that may change, tests included; any other change goes to a person
     - src/foo/**
     - tests/test_foo.py
   roadmap: process/S5  # the roadmap step this task implements (docs/roadmaps); every role is told its purpose
   areas: [pipeline]    # ledger areas it touches; their decisions go to every role (default: all areas)
   ---
   ```
   A `## Guarantees` section (`- G1: ...`) lists the promises the change must keep; a reviewer may then block on
   the spec only by naming the guarantee it breaks.
   The body says the following. The implementer has none of the conversation's context, so the spec and the
   brief must be enough to do the work.
   - **Goal**: what it is for, and why it is needed
   - where it changes (paths, function names) and the expected behaviour
   - **Input domain**: the inputs that really occur. **Out of scope**: inputs it does not handle (huge values,
     odd types...). A reviewer cannot call a finding on an out-of-scope input blocking; without these, rounds are
     wasted on inputs that never come.
   - acceptance criteria (inputs and expected outputs, commands to run)
   - final checks the implementer must not see go in the front matter's `acceptance:` (a list of commands). The
     implementer and reviewers never get them; they run after verification, and a failure reports only its
     number (this keeps the work from overfitting to a visible check).
   - what must not be done
   A good size is 1-3 files, 150-300 lines; split anything larger. After two rejections, split rather than grow.
4. **Run it**: `ageha run -C <repo> spec.md` with Bash's run_in_background, then wait for the notification.
   Inside Rex no tab is opened (D-0046): the task runs in the background and `ageha run` follows its output; the
   dashboard is a pane beside the caller, and under it one pane shows one task's implementer as an interactive
   Claude Code session (when its config trusts the worktree: `ageha setup`; other tasks run it headless).
   `ageha watch` lists every agent at work (tasks and Claude Code subagents): Enter shows one's actions and
   thoughts, `p` jumps to the implementer's pane, `i` types an instruction to it. `ageha watch ID` shows one
   task. The task keeps going when its caller ends.
   The outcome is the exit code and the last JSON (`status`, `stop_reason`, `final_patch`); `ageha status <id>`
   also gives the next step.
   - `0` merged: done. Check what was merged with `git show` before reporting (on GitHub the local branch is
     fast-forwarded too).
   - The spec review no longer ends the task: its blocking issues (each must quote the spec) go to the architect
     model, which amends the spec inside the task (`spec-r<n>.md` keeps each revision, `spec.md` is the current
     one), and the review checks the amendment; later passes may block only on amended text. It goes on while
     each pass resolves an issue. A spec that passed once is recorded; the same text is not reviewed again.
   - `4` escalated, `contract_rejected`: the architect could not get the spec accepted (a pass resolved nothing,
     its amendment would have dropped part of the Goal, Guarantees or Must not, or no model can amend). The open
     issues are in `contract.findings`; the branch and worktree are kept. Revise the spec yourself and
     `ageha resume <id> --spec <amended spec>`. (Old records may still show status `5` contract_rejected.)
   - During implementation a consult (except `too-big`), an intent redesign and a spec conflict also go to the
     architect first: it amends the spec, the amendment passes the contract review, and the implementer goes on
     in the same task and worktree (`redesign` and `spec_amended` events). The stops below reach you only when
     the architect could not amend (its refused amendment is named in the message) or after 3 such redesigns.
   - A model out of service (usage or rate limit, not logged in) hands its role to another eligible model inside
     the task (`model_unavailable` event); a rate-limited one rests until it is back, and new tasks leave it out.
     A missing dependency runs the repository's setup once (`environment_repaired`). Only when no model is left
     for a role does the task stop (`unavailable` / `rate_limited`).
   - `4` escalated, `stop_reason` `spec_conflict`: a reviewer showed that the spec contradicts itself, so no
     implementation can pass. Redesign, do not retry: read the conflicting findings (both sides are in
     `evidence`), decide which requirement gives way or what replaces both, and write the amended spec. If the
     redesign changes what the person asked for (behaviour they would notice), ask them first; otherwise go on.
     Then `ageha resume <id> --spec <amended spec>`: the saved work and the open findings carry over.
   - `4` escalated, `consult`: the implementer stopped to consult (kind, evidence and proposal in
     `rounds[-1].consult`). Answer it in one turn: amend the spec and `ageha resume <id> --spec <amended spec>`,
     or split the task; a `decision-conflict` consult goes to the person if the decision itself should change.
   - `4` escalated, `intent`: the intent review found it is not the right change for the step (reasons with
     evidence in `rounds[-1].intent`); no code review ran and it cannot be approved. Redesign and resume, or
     discard. Every report names an `owner` (architect, chief, person): act on yours at once.
   - A roadmap step allows one redesign and a roadmap three. A redesign is a task on the step that implemented
     and stopped for its design (`intent`, `consult`, `spec_conflict`, `not_fixed`, `no_progress`,
     `max_rounds`); timeouts, interruptions, agent errors and rebase conflicts do not count, and resuming such a
     stop on the same step is never refused. Over budget, `run` and `resume` refuse before anything changes;
     then cut the scope explicitly or ask the person, and only then go on with `--over-budget "REASON"`
     (recorded).
   - `4` escalated, other reasons: read `stop_reason`. `not_fixed` (none of the earlier findings got fixed): split the spec or
     state the input domain. `no_progress`: the findings did not decrease, two rounds made no changes, the same
     verification failure repeated, or the code went back to an earlier round's state. Rounds have no fixed
     count: work goes on while it progresses; `max_rounds` is only the runaway rail (8 rounds of one spec
     revision, still converging): analyse the findings left. The work stays in the worktree and in
     `final.patch`. To go on, `ageha resume <id> [--spec amended spec]` (carries the work and the open findings
     over); otherwise `ageha discard <id>`. If the review seems too strict, point the person to `ageha approve`
     (it shows the open findings and asks).
   - `3` needs_human: verification and review passed, but the merge policy wants a person (changes to tests,
     verify, lint or CI settings, dependencies, migrations, deletions, out-of-scope changes). Summarise the
     reasons and the diff for the person.
   - `1` error: for `stop_reason` `timeout` or `output_cap`, make the task smaller. `interrupted` means it was
     stopped (the work is saved). Otherwise read the logs and report the cause.
5. **Only the person approves.** `ageha approve` is run by a person at an interactive terminal; it does not run for
   agents. Do not try to run it and do not work around it. Tell the person that running `ageha approve` in their
   own terminal (a Rex pane, for example) shows a summary and takes y / N / q.
6. **Report** in the format of `engineering-workflow`, "11. Reporting the result", and include:
   - who did what (which model implemented, the independent reviewers' verdicts, the deterministic checks)
   - whether it merged, and if it stopped, which kind of stop
   - the findings raised in review
7. **Other tools**: to implement one small spec twice in parallel and keep the better, `ageha compete spec.md`
   (the choice is made on recorded evidence, not by an LLM). For a second opinion on a design decision,
   `ageha council "question" --context FILE` (agents from different companies answer independently; the answers
   are aggregated by evidence; never include secrets for models with egress; `--private` keeps it on this machine).
8. **Prevent recurrence**: `ageha stats` shows review findings that keep coming back; `ageha optimize run` the
   weekly metrics. For a kind seen three times or more, propose a lint rule, a type or a test; the person decides.
   Add each fixed failure to `evals/cases` as a case (`ageha eval` replays them in every `make verify`).
