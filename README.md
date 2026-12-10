# ageha

A personal harness for coding agents. You describe a change; an orchestrator agent writes a small spec; ageha
has one model implement it, independent models of other lineages review it, deterministic checks decide, and a
policy merges it, asking you only when the change touches what produces the verdicts.

It runs on one developer machine, on top of agent CLIs (Claude Code, Codex CLI, Antigravity CLI). Models are not
named in the code: each is described by its traits in `models.json` (reasoning, calibration, tool use, cost,
lineage, ...), and the roles are cast from those traits. A self-hosted model behind an Anthropic-compatible
endpoint works the same as a hosted one.

## How a task flows

```
spec ─► spec review ─► implement ─► verify (make verify) ─► review ─► decide ─┬► merge (local, or a pull request)
                           ▲                                                  ├► next round
                           └──────────── findings handed back ◄───────────────┴► stop, with a typed reason
```

- **Execution is the evidence.** The project's own `make verify`, plus acceptance checks the implementer never
  sees, decide pass or fail; reviewers' agreement alone never does.
- **Reviews are calibrated.** A blocking finding must show a real failure inside the spec's input domain;
  reviewers come from a lineage other than the implementer's.
- **Nothing is lost.** Every stop (timeout, budget, no progress, ...) saves the work as a patch and records why;
  `ageha resume` continues it. Every event goes to an append-only log.
- **You approve only what changes the judges**: the merge policy, verification, model profiles, tests losing
  cases or assertions. Everything else merges on its own once checks and review pass.
- **The implementer is confined**: an OS sandbox with no network, writes only in its worktree.

## Watching and steering

Inside the Rex terminal multiplexer each task gets its own tab: progress, the agents' actions, a shell in the worktree,
and the implementer itself as an interactive session you can read and type to. The task also reports its state to
Rex, so the tab shows a spinner while it works, and Rex marks it and notifies you when it is done or needs you.
`ageha watch` lists every agent at work (tasks, interactive Claude Code sessions, subagents):

| Key | |
|---|---|
| ↑ ↓ | select |
| Enter | the selected agent's latest actions and thoughts |
| `t` / `p` | jump to its tab / pane |
| `i` | type an instruction to it |

Outside Rex everything works headless. Repositories in the bare layout get their worktrees from
[workmux](https://github.com/raine/workmux).

## Getting started

Requirements: Linux, Python 3.12, git, and at least one agent CLI signed in (Claude Code to start). Optional:
`gh` (pull-request mode), Rex, workmux, Langfuse (tracing).

```
git clone https://github.com/ryosk7/ageha.git ~/.config/agents
~/.config/agents/bin/ageha setup        # launchers, hooks, a pinned virtualenv; reports every change
ageha                                   # the first run asks a few questions once (see `ageha config`)
```

Machine-specific values (endpoints, model ids, config dirs) go in `~/.config/ageha/models.local.json`, your own
settings (report language, commit author, merge mode, notifications) in `~/.config/ageha/settings.json`, and
per-project overrides in `~/.config/ageha/projects/`. None of them is ever written into a repository.

## Everyday commands

Usually the orchestrator agent writes the spec and runs the task; what you use is:

```
ageha watch            # the agents at work
ageha approve          # decide on changes waiting for you (y / N / q)
ageha status [ID]      # tasks, their state and the next step
ageha config           # your settings; --project for one repository
```

Also: `ageha run SPEC.md -C REPO`, `resume`, `discard`, `recheck`, `history`, `stats`, `council` (independent
answers from different vendors' agents, aggregated by evidence), `compete` (implement twice, keep the better),
`eval` (the harness's own regression cases, and pass^k with real models), `models observe`, `deps`, `setup`.
`ageha --help` lists them all.

How to write a spec: [skills/agent-task/SKILL.md](skills/agent-task/SKILL.md).
The design, its principles and why each part exists: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Development

```
make verify     # compile, unit tests (tests/, hooks/), and the regression cases in evals/
```

Changes to ageha itself go through ageha. The interface is English.

## Status

A personal project, used daily by its author and shaped by the failures it met; interfaces change without
notice.

## License

MIT. See [LICENSE](LICENSE).
