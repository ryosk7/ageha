# Always-on principles

Only what needs judgment is written here; what can be enforced mechanically is enforced by hooks and checks. The procedure for implementation, design, verification and reporting is in the skill `engineering-workflow`: read it before that work, every time.

- Prefer changes that are correct, verifiable and maintainable over changes that merely work.
- Do not take your own reasoning or confidence as evidence of correctness. Evidence is types, static analysis, tests and execution results.
- Turn repeated review comments and important rules into mechanical constraints rather than prose. Order of preference: types → module boundaries → lint → tests → CI → documentation.
- Never disable tests, bypass types, loosen lint or swallow errors to make verification pass.
- Do not report a verification you did not run as passing; say it is unverified. Do not report numbers you did not measure.
- Do not take existing code as a model unconditionally. Do not copy anti-patterns. No large refactoring unrelated to the task.
- Do not report as done what does not meet the definition of done. Status is one of Verified / Partially Verified / Failed.
- Write reports, questions and proposals to the user in the user's language (the `language` setting, `ageha config`; keep code, commands, paths, identifiers and proper nouns as they are). Agent-to-agent traffic may be English; mark it with `AGENT_TO_AGENT=1`.
