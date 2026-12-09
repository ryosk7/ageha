"""agentkit: the deterministic loop behind `agent-task`.

Roles (Anthropic planner / generator / evaluator split):
  * orchestrator (claude, interactive): research, design, writes the spec
  * implementer (claude-qwen):          edits code in an isolated worktree
  * reviewer (fresh claude -p):         reviews the contract, then adversarially reviews the diff

Control flow, merge policy and bookkeeping live here, in code, not in prompts.
Modules: gitutil (git plumbing), spec (task contract), policy (what needs a human),
verify (deterministic checks), agents (model calls), store (task state + ledger),
task (the loop), cli (argument parsing).
"""
