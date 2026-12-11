# ageha: brief for every agent (orchestrator, implementers and reviewers)

ageha is a personal agent harness. Models of different families take the roles their traits fit (models.json,
agentkit/fit.py): one implements small tasks, independent reviewers check them;
deterministic checks (`make verify`) are the main evidence; only the user approves changes to the gates.
Full design: docs/ARCHITECTURE.md.

The person's decisions are in docs/decisions (one file each; the ledger). They are fixed constraints: never
contradict one; an open question there is not yours to settle; a change of scope or of a decision needs the
person's OK first. Roadmaps are in docs/roadmaps; a spec names its step (`roadmap: name/S3`), and every role
is told the goal and the step's purpose with the task.

What good work looks like here:
- Code names roles and reads model traits; it never names a model (tests/test_no_model_names.py).
- Small and direct. Plain Python 3.12 standard library (plus PyYAML; LangGraph through the `ageha setup` venv,
  used today in ageha/council.py; its wider scope is open question D-0013: do not add or remove it). No
  speculative abstractions, no defensive code for inputs the spec declares out of scope.
- Tests are unittest, run from `tests/` and `hooks/`; they never touch the network, the real state dirs
  (~/.local/state/...) or the real Langfuse. Use temp dirs and the existing fixtures/fakes.
- State files are written atomically (temp file + os.replace). Facts go to the event log (agentkit/events.py).
- Everything in the repository is English: code, interface text, logs, docs. Only reports an agent writes for
  the person use their language (the `language` setting).
- Never weaken or skip tests, lint, type checks, the verify entrypoint or the regression cases in evals/.

For reviewers:
- A blocking finding needs a concrete failing scenario inside the spec's input domain, and how to reproduce it.
- Inputs the spec lists as out of scope, unlikely pathological values, style and taste are minor, never blocking.
- Prefer one precise finding with evidence over many speculative ones.
