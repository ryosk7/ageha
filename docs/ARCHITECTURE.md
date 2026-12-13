# ageha architecture v5

As of 2026-12-09. Built on v2 (a survey of best practices), fixed against the failures measured that day (v3),
implemented up to the design goals (v4), and reworked to treat models by their traits (v5).
The short summary for agents is `AGENTS.md` (given to the implementer and every reviewer, every time).

## Purpose
On one person's development machine, combine several models with different traits, each in the role it does best,
so that **small, correctly verified changes keep landing, with a person only approving**.
Verifiable quality, and a system that improves from its failures, come before volume.

## Roles
| Who | Role |
|---|---|
| The person | Sets the direction. Approves changes to what produces the verdicts (only they can approve) |
| Claude (orchestrator) | Research, design, specs, splitting tasks. Reads the results and decides the next step |
| The implementer model | Implements one task. Which model is chosen from the traits (see "Models and traits") |
| The reviewer models (another lineage too when the risk is high) | Check the diff against the spec |
| The execution gate (`make verify`) | The main evidence for pass or fail |

## Flow (one task)
```
spec ─► spec review (a spec that passed once is not reviewed again)
     ─► implement ─► verify (make verify) ─► review ─► decision function ─┬► merge (automatic, or waiting for approval)
                         ▲                                                  ├► next round
                         └─────────── findings handed back ◄────────────────┴► stop (with a typed reason)
```
Every event goes into an append-only event log (SQLite). State and the next step are derived from the log.

## Principles
1. **The verdict rests on execution results.** LLM review is an aid. Reviewers agreeing is no reason to pass.
2. **Share the direction.** Besides the spec, the implementer and the reviewers get the project's short summary
   (`AGENTS.md`) every time. A spec states "why" (Goal), the input domain (Input domain) and what is out of
   scope (Out of scope).
3. **A blocking finding needs a real failure.** "Blocking" is only a finding that shows a failure that really occurs
   within the spec's input domain, with a way to reproduce it. Anything else (impossible inputs, taste, demands
   not in the spec) is recorded as minor. (2026-12-09: findings about huge integers and odd types spun three
   rounds and made the code needlessly heavy.)
4. **Keep spec review stable.** A spec can be sent back only for a defect that names an acceptance criterion (not
   checkable, contradictory, missing a requirement the goal needs, dangerous), and it must quote the spec
   verbatim (checked). Everything else is advice. A spec that passed once is recorded by hash and not reviewed
   again (the same spec once passed and once came back with ten findings). **Spec defects are repaired inside the
   task** (v6, docs/design/lifecycle.md): the architect model amends the spec as a new revision, keeping the
   title, Goal, Guarantees and Must not (it may add to them, never remove; checked), and the review answers each
   issue as resolved or not; a later pass may block only on text the amendment changed. The loop goes on while a
   pass resolves something (2026-12-10..11: 32 of 72 tasks had ended at the spec review, one spec took 17 tasks).
   The same holds during implementation: a consult (except `too-big`), an intent redesign and a spec conflict go
   to the architect, the amendment passes the contract review, and the implementer continues in the same
   worktree on the new revision (which gets its own intent review and a fresh code review).
   A model out of service (a usage or rate limit, not installed, not logged in) gives its role to another
   eligible model inside the task, and a rate-limited one rests until its CLI says it is back (`resting.json` in
   the state dir; later tasks leave it out). A verification that fails for a missing dependency runs the
   repository's own setup (`make setup`, a `setup` script, `npm ci`) once and verifies again.
5. **Small tasks.** About 1-3 files, 150-300 lines, under 20 minutes; never beyond the size the implementer
   handles well (`good_diff_lines`). (A ~700-line task stopped with its findings never going down.)
6. **Never discard work.** However a task stops, the diff is saved and the reason recorded with its type. Nothing
   is left "running".
7. **Keep going while things get fixed; stop early only when nothing does.** From round 2 on, the review judges
   whether each blocking finding of the previous round was fixed (`previous`). If even one was, the task goes to
   the next round even with new findings. If none was, it stops (`not_fixed`). Judging by counts alone stopped
   real progress where fixes surfaced new findings (2026-12-09).
8. **Model weaknesses are written as traits, and the policy compensates.** For example a model whose thinking
   does not stop (`thinking_runaway`) gets a thinking budget (without one it spent all 16k tokens thinking and
   wrote nothing). No code branches on model names.
9. **Every part states why it exists**: which weakness of which model it compensates. When models change, check
   whether it can go.
10. **A person judges only changes to what produces the verdicts**: the merge policy and its inputs (`policy.py`,
   `verify.py`, `spec.py`, `task.py`, `reviewers.py`, `fit.py`, `models.json`, `agentkit.json`), the entry points of
   verification (`Makefile`, `evals/**`), the gate hooks, the fake agents the regression tests use, and the
   person's instructions. Everything else merges automatically once verification and an independent review pass.
   Expected values in existing tests may change with the spec; a person looks only when test cases or assertions
   disappear, become always true, imports are swapped or skips are added (stopping on any changed line called a
   person for every spec that changed a displayed text; 2026-12-09, PR #2). When the policy changes, `ageha
   recheck` re-judges waiting tasks under the current policy (it does not replace a person's approval). When main
   moves just before the merge and the rebase conflicts, the work is put on the new main with the conflict markers
   left in and the implementer resolves them (a person looks only if it conflicts again).

## Parts
| Part | Where | Weakness it compensates |
|---|---|---|
| Spec parsing | `agentkit/spec.py` | Vague requests |
| Spec review and pinning | `agentkit/agents.py`, `agentkit/pins.py` | Defects before implementation; review verdicts that vary |
| Implement-and-verify loop | `agentkit/task.py` | Nobody writes it right in one go |
| Decision function | `agentkit/decide.py` | Spinning, the same finding over and over |
| Event log | `agentkit/events.py` | State that disagrees; missing records of tasks that stopped midway |
| Typed stops and saved diffs | `agentkit/task.py`, `agentkit/store.py` | Lost work |
| Merge policy | `agentkit/policy.py`, `.agent-policy.json` | The system changing its own verdicts |
| Reviewers from other companies | `agentkit/reviewers.py` | One model's systematic blind spots |
| The `ageha` command | `ageha/` | Too many operations, hard to follow |
| Progress views | `ageha watch`, `ageha/board.py` (pure functions that build steps from events), `ageha/tui.py` (rich) | Not seeing what is happening |
| Interface text | `agentkit/text.py` (`say()` only fills an English template) | The interface is English only (decided 2026-12-10). Model translations made at run time and kept on each machine went unreviewed and drifted ("pane" became "bread"), so they were dropped. The person's language (`language` setting) is used only in prompts whose answer the person reads (reports, answers). `tests/test_text.py` checks there is no Japanese in code |
| The person's settings and onboarding | `agentkit/settings.py`, `ageha/onboarding.py`, `ageha config` | Language, commit author, extra trailer, default merge mode and notifications scattered around. Asked once, the first time `ageha` runs in a terminal; changed with `ageha config`. Per-project overrides live only on this machine (`~/.config/ageha/projects/`), never in a repository. Settings that decide verdicts (agentkit.json, the policy) cannot be changed here |
| Confining the implementer | `agentkit/runtimes.py` (`sandbox_settings`) | Instructions hidden in a spec or code making it read keys or send data out. Commands run in an OS sandbox (bubblewrap): no network, writes only in the worktree, no reads of $HOME. Read/Edit cannot read outside the working directory. Without a sandbox it does not run |
| Test strength | `agentkit/verify.py` (`test_strength`) | Added tests that check nothing. The change's tests run against the original code; if they still pass, the reviewers are told as a fact |
| Token budget | `task_token_budget` in `agentkit.json`, `agentkit/config.py` | A runaway task spending without limit. Over budget it stops with `budget` (the work is saved) |
| Notifying the person | `agentkit/notify.py` | Nobody noticing a task waiting for them. A notification to the tab's terminal and the person's `notify_command` setting (a phone, for example) |
| Tasks in the background, seen in one dashboard | `agentkit/rexui.py` | Having to go and look; tabs piling up (48 left behind on 2026-12-11; D-0046: no tab per task); the task dying with its caller's session. `ageha run` starts the pipeline in its own session and follows its output; the dashboard is a pane beside the caller. In the foreground the pipeline reports its state to Rex (program status, OSC 7501) |
| The task queue | `agentkit/queue.py`, `ageha queue` | The machine idle while specs wait for someone to start them (roadmap process/S10; D-0033, D-0044). `ageha queue add SPEC [--after ID]` copies the spec; an entry is `queued`, `starting` (a slot reserved, with the cast it was admitted with), `started` (its task attached), `failed` (`launcher_gone`, `launch_failed`, `cast_changed`, with the launch's exit and log) or `dropped`. `fill` starts the oldest entry whose `after` tasks merged while fewer than the `max_running_tasks` tunable run and, until models/S3, every endpoint of its cast is held fewer times than its `concurrency` in models.json; the check and the reservation are one holding of the queue lock. It runs when a task reports, when a launcher ends, on `queue add` and on `queue fill`; there is no watcher, so a hand-started task process killed before its end does not refill (the manager, team/S2, and the sweep handle that). A launcher (`ageha queue launch`) runs `ageha run` only after claiming its entry while it is still `starting`; a dead launcher's process group is killed before its entry fails. The task starts with the reserved cast (or fails `cast_changed` before any record), and a re-cast mid-task moves only to endpoints with room, under the same lock. Stopped tasks are not resumed here (team/S2) |
| The implementer in a pane | `agentkit/panes.py`, `agentkit/pane_exec.py` | Not seeing what the implementer thinks; no way to tell it something midway. Inside Rex the implementer runs as an interactive Claude Code session in the one pane under the dashboard (one task holds it at a time; the others run headless; it closes when that task ends): the first message is the instruction, the Stop hook's record says it is done, and it is ended by pid. Same permissions as headless, refusing anything else without asking (`dontAsk`). Falls back to headless when its config does not trust the worktree (`ageha setup` adds that), outside Rex, or when the prompt is too long |
| The agents at work | `ageha watch` (`ageha/fleet.py` data and keys, `ageha/tui.py` drawing) | Not seeing which agent does what; the effort of going to look or to tell it something. Lists tasks, interactive Claude Code sessions in Rex panes (found through each session's `<config>/sessions/<pid>.json` and its REX_BLOCK) and Claude Code subagents; Enter opens a detail view of actions and thoughts, `t` jumps to the tab, `p` to the pane, `i` types one line to the implementer's or the session's pane. Subagents run inside their parent session, so they can only be watched |
| Every agent's state | `ageha team` (`ageha/team.py`), `/team` in the chat, and the team section of the interactive `ageha watch` | State spread over tasks, events, stop owners, resting models and the chat; one reader serves the person and the manager of team/S2 |
| Every model's work, live | runtime calls stream reduced, masked events to the task's `logs/*.stream`; `ageha/fleet.py` (`task_actions`) reads them with the task's transcripts, for the dashboard and `/doing` in the chat (`ageha/chat.py`), for every vendor | Seeing only Claude Code's work, or other models' only at the end (D-0048) |
| Where worktrees live | `agentkit/worktrees.py` (workmux for bare repositories) | Worktrees scattered out of sight |
| Weekly trace report | `agentoptimize/` | Waste nobody sees |
| Observation | Langfuse (`agenttrace/`) | For observing only, never for verdicts |
| Hidden acceptance checks | the spec's `acceptance` (`agentkit/verify.py`) | Overfitting to the visible checks |
| Resuming | `ageha resume` (`agentkit/task.py`) | Redoing stopped work from scratch |
| Checks on every edit | `hooks/edit_check.py` (PostToolUse in the configs of models that implement) | Noticing a syntax error many turns later |
| Regression tests of the harness | `evals/cases`, `ageha eval` (part of `make verify`) | Fixed failures coming back; optimization grading itself |
| Parallel test runner: each test module of `make verify` in its own worker, the same test ids as serial discovery, workers per CPU a tunable, every run recorded (`test_runs.jsonl`), an interrupted run leaves no process behind | `tools/ptest.py` | Slow verification repeated three times per task (D-0051) |
| Council | `ageha council` (LangGraph, resumable with SQLite) | One model's assumptions |
| Competing implementations | `ageha compete` | The variance of a single implementation |
| Model traits | `models.json`, `~/.config/ageha/models.local.json`, `agentkit/registry.py` | Model dependencies scattered through the code |
| A policy that derives behaviour from traits | `agentkit/fit.py` (pure functions) | Hard-coded roles and settings |
| Tunables: every runtime-shaping number a starting value with a rail, learned values local and audited | `agentkit/tunables.py`, `tests/test_tunables.py` (rejects new fixed constants) | Limits set for one situation outliving it (D-0044) |
| Connection adapters | `agentkit/runtimes.py`, `adapters/anthropic_proxy.py`, `bin/ageha-agent` | Differences between CLIs leaking everywhere |
| Adaptive admission: every runtime call waits for a slot of its endpoint's scope across ageha processes; the limit starts at the model's concurrency, drops on an overflow or rate limit under load and grows back after successes; `ageha models` shows it | `agentkit/admission.py`, `agentkit/runtimes.py` (`_admission_slot`, `_report`) | Calls overrunning an endpoint's capacity (D-0033, D-0044) |
| Reproducible environment and pinned dependencies | `ageha setup`, `ageha deps`, `deps.json` | Manual setup; unchecked updates |
| Improvement proposals | `ageha optimize propose` | Measurements that never lead to improvements |

## Models and traits
A model is treated the same wherever it runs. Only its traits differ, and the harness derives behaviour from them.
- **Traits (`models.json`)**: reasoning strength (reasoning), few off-target rejections (calibration), reliability of
  structured output (structured), skill with tools (tool_use), the output cap, the diff size it reliably finishes
  (good_diff_lines), how many it handles at once (concurrency), cost, thinking that does not stop
  (thinking_runaway), lineage (family). Values come from observation or measurement, with the grounds in
  `observed`.
- **Connection**: runtime (claude-code, codex-cli, agy-cli), command, model id, an Anthropic-compatible server
  (endpoint). Machine-specific values (addresses, the model id a server serves, config directory, aliases, whether
  data leaves the machine = egress) go in `~/.config/ageha/models.local.json`, never in the public repository.
- **Policy (`agentkit/fit.py`)**: the implementer is the cheapest model that handles tools. Spec and code review
  go to a model with strong reasoning and high calibration, preferring a lineage other than the implementer's
  (the same lineage shares blind spots). For risky changes, one more reviewer from each lineage not yet present.
  The council takes the best of each lineage. Call settings (thinking budget, diff limit, parallelism) also come
  from the traits.
- **Secrets**: models with egress get only what may be sent (`ageha council --private` uses only models that keep
  the data on this machine).
- **pass^k**: `ageha eval --real` runs the default probe (`evals/probe/spec.md`) k times in a fresh small
  repository and records whether every run merged, and the cast, in `~/.local/state/ageha/pass-k.jsonl`.
  Scheduled runs are opt-in (they call real models): only when the overlay file has
  `"pass_k": {"on_calendar": "Sun 03:00", "k": 3}` does `ageha setup` install a systemd timer.
- **Review from the records**: `ageha models observe` collects each model's record from the tasks (the share of
  blocking findings without grounds, unusable reviews, how tasks stopped, the diff sizes that did and did not
  converge) and proposes changes to `models.json` with the evidence. It writes nothing: `models.json` decides the
  cast, so changing it needs a person's approval (it is judged by the merge policy).
- `tests/test_no_model_names.py` checks that no model names are written in code. A new model becomes usable by
  writing its traits into `models.json`.

## Event log
`~/.local/state/agent-task/events.db`, table `events(task_id, seq, ts, type, payload)`, append-only.
Types: `task_started`, `contract_reviewed`, `contract_pinned`, `spec_amended`, `spec_amendment_refused`, `redesign`, `model_unavailable`, `environment_repaired`,
`implemented`, `verified`, `reviewed`, `decided`, `stopped`, `merged`, `needs_human`, `approved`, `discarded`, `synced`, `imported`. `task.json` is a copy for
display; the log is the source of truth.

## Kinds of stop
`contract_rejected` (the architect could not get the spec accepted: revise it and resume), `not_fixed` (none of the previous findings was fixed), `no_progress` (the
fallback when there is no judgement: findings do not go down), `oscillation` (the same finding again and again),
`held` (kept as a candidate of `ageha compete`), `max_rounds`, `timeout` (the agent ran out of time), `output_cap`
(the output cap), `agent_error`, `interrupted` (a signal), `stale` (the process vanished), `gate_failure` (a rebase
conflict, for example), `budget` (the token budget).
Every one saves the diff to `tasks/<id>/final.patch` and keeps the worktree and the branch. A stopped task is
continued with `ageha resume`, or taken over by a person with `ageha approve` (it shows the open findings and asks).

## What it does not do
- Multi-round debates, passing on reviewer agreement alone, self-correction without outside evidence.
- Specs that grow with every finding (split after two rejections).
- Long context files written by an LLM (`AGENTS.md` is written by a person and kept within 80 lines).

## Council and improvement
- Council: the same question is answered independently by agents from different companies (none sees the others'
  answers); a judge reads them anonymised and in random order, weighs the claims with evidence, and writes the
  conclusion, what everyone supported, where they disagreed and what decided it. No majority vote, no multi-round
  debate.
- Improvement: `ageha optimize run` (weekly measurement) → `propose` (only writes evidence-backed proposals as
  specs) → a person picks one and runs `ageha run`. Verification includes the regression tests, and `evals/**` and
  the verdict machinery cannot change without a person's approval, so optimization cannot change its own grading.

## Roadmap
| Stage | Content |
|---|---|
| Done | Thinking budget, narrower spec-review verdicts, shared direction, review criteria, spec pinning, never discarding, the event log and decision function, the `ageha` command (approve, progress, post-merge sync, resume), hidden acceptance checks, per-finding convergence, checks on every edit, the regression suite, council, competing implementations, agent registration, `ageha setup` / `deps`, improvement proposals |
| Done (v5) | Models by traits (`models.json`, `fit`, connection adapters), `ageha models observe` (proposals appear in the monthly hygiene report), scheduled pass^k (the default probe and history of `ageha eval --real`, a timer enabled by `pass_k` in the overlay file) |
| Done (2026-12-09) | Moved to a bare repository (`~/dev/ageha/.bare`, worktrees `main` and `foundation`, `~/.config/agents` a symlink to `main`) |
| Done (2026-12-09) | Scheduled pass^k (Sundays 03:00, k=3) |
| Done (2026-12-09) | Views and workplaces: rich screens (`ageha watch` for everything, `ageha watch ID` for one task's steps, `--feed` for the agents' actions), a Rex tab per task (progress, actions, a shell in the worktree; the outcome in the tab's name; closed once merged), worktrees made by workmux for bare repositories (`~/dev/<repo>/<task>`, listed by `workmux list`) |
| Done (2026-12-09) | Tasks run inside Rex: there `ageha run` starts the pipeline itself in a new tab and waits for the result with `rex wait`. The task is visible in its tab, stops when the tab is closed (the work is saved), and keeps going when its caller (an agent's session) ends. A merged task whose caller is gone closes its own tab |
| Done (2026-12-10) | The implementer runs in an interactive pane, and `ageha watch` became a list you can select, look into, jump from and instruct (subagents included) |
| Done (2026-12-10) | English-only interface; the person's settings with a one-time onboarding and `ageha config`, per project on this machine |
| Done (2026-12-10) | From a survey of other harnesses (independent surveys by Claude, Codex and Gemini): confining the implementer, measuring test strength, a token budget per task, notifying when a task waits for a person |
| Next | Correct the values in models.json with measurements, from the scheduled runs and `ageha models observe` |

### Moving to a bare repository
Do it while no task is running (`ageha status` shows none running). Hooks and launchers point at
`~/.config/agents`, so that path stays as a symlink.
1. `git clone --bare ~/.config/agents ~/dev/ageha/.bare`, `echo 'gitdir: ./.bare' > ~/dev/ageha/.git`,
   `git -C ~/dev/ageha config remote.origin.url https://github.com/ryosk7/ageha.git`,
   `git -C ~/dev/ageha config remote.origin.fetch '+refs/heads/*:refs/remotes/origin/*'`
2. `git -C ~/dev/ageha worktree add main main`; make worktrees of working branches such as foundation the same way
3. `mv ~/.config/agents ~/.config/agents.old && ln -s ~/dev/ageha/main ~/.config/agents`
4. Move untracked machine-local files (`langfuse.env`, for example) over from `agents.old`. Check that
   `ageha setup --check` is all OK and `make verify` passes
5. Worktrees of old tasks point at the `.git` of `agents.old`; clear them with `ageha discard`, then remove `agents.old`
