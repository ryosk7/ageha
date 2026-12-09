"""agenthygiene: keeps agent instructions and memory from going stale or bloating.

Why (see the 2026-12-08 research): stale instruction lines make agents waste tool calls and agents never fix
them; instruction files only grow ("ratchet") and long ones get ignored; auto-memory keeps stale facts.

Modules: config (hygiene.json), refs (paths/commands mentioned in instructions still exist), budget
(bytes of always-loaded instructions), memory (last-verified dates), review (monthly LLM-drafted proposals,
human decides), cli.
"""
