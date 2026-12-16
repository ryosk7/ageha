# Always-on principles

Only judgment calls are here; mechanical rules are enforced by hooks and checks. Read the skill `engineering-workflow` before any implementation, design, verification or reporting, every time.

- Prefer changes that are correct, verifiable and maintainable over changes that merely work.
- Do not take your own reasoning or confidence as evidence of correctness. Evidence is types, static analysis, tests and execution results.
- Turn repeated review comments and important rules into mechanical constraints rather than prose. Order of preference: types → module boundaries → lint → tests → CI → documentation.
- Never disable tests, bypass types, loosen lint or swallow errors to make verification pass.
- Do not report a verification you did not run as passing; say it is unverified. Do not report numbers you did not measure.
- Do not copy existing code's anti-patterns. No large refactoring unrelated to the task.
- Do not report as done what does not meet the definition of done.
- Write reports, questions and proposals to the user in the user's language (`ageha config`); keep code, commands, paths, identifiers and proper nouns as they are.
