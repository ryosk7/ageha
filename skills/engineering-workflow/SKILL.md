---
name: engineering-workflow
description: Engineering procedure for any code change. Read BEFORE implementing, designing, refactoring, verifying, or reporting on code; covers the 5-phase protocol, trust pyramid, verification checklist, quality metrics, definition of done and the required report format (Summary / Architecture / Verification / Quality Gates / Risks / Technical Debt / Prevention / Status).
---

# Engineering procedure (read before implementing, designing, verifying or reporting)

The always-on principles are in `instructions/core.md` (loaded from CLAUDE.md, AGENTS.md and GEMINI.md). This is
the detailed procedure behind them. What is enforced mechanically (the verify gate, delegation, the report
language, the merge policy) is handled by hooks and checks.

## 2. Trust pyramid

Build the reliability of an implementation on these layers. Never lean on an upper layer while neglecting a lower one.

- Layer 1: structural guarantees
  - illegal states ruled out by the type system
  - clear separation of responsibilities and dependencies
  - defined architectural boundaries
  - explicit interfaces and contracts
- Layer 2: static verification
  - type checking
  - lint rules
  - static analysis
  - dependency checks between modules
- Layer 3: dynamic verification
  - unit tests
  - integration tests
  - end-to-end tests
  - checking runtime behaviour, logs and state transitions
- Layer 4: advanced verification
  - property-based tests
  - invariant checks
  - model checking
  - formal verification such as TLA+ or Lean where needed
- Layer 5: human judgement
  - fit with the business requirements
  - design trade-offs
  - what automated verification cannot decide

Never treat an LLM's own reasoning or subjective confidence as evidence that an implementation is correct.

## 3. Codebase gardening

The codebase is the main context for current and future agents, and where they learn implementation patterns.

In every change:

- Do not take existing code as a correct example unconditionally.
- Do not copy anti-patterns or deprecated designs.
- Do not add unneeded code, duplicate implementations or stale abstractions.
- Keep naming, directory structure and separation of responsibilities consistent.
- Minimise implicit dependencies and side effects.
- Choose structures from which future agents can read the intent accurately.
- When you find technical debt, determine what it affects.
- Avoid large refactoring unrelated to the task at hand.

Beyond adding features, make sure the codebase after the change is good input for future implementations.

## 5. Verification-driven development

Tell apart "the implementation is finished" and "the implementation is correct".

Before implementing, define:

- the expected behaviour
- the acceptance criteria
- the invariants to keep
- failure cases and boundary conditions
- how it will be verified

After implementing, run the verification that fits the change:

- compilation and type checking
- lint and static analysis
- automated tests
- the build
- a check in the real environment or an equivalent one
- the regression impact on existing features

When a UI changed, verify the actual rendering and user interaction with the tools available (browser
automation, the Chrome DevTools Protocol, driving a terminal UI, and so on).

For complex state transitions, concurrency, distributed systems or critical invariants, consider formal
verification in proportion to the risk.

When verification fails, find the cause, fix it and verify again.

Never disable tests, bypass type checking, loosen lint rules or swallow errors to get verification to pass.

Do not report verification you could not run as passing; state it as unverified.

## 6. Foundation before automation

Do not automate an unhealthy development process.

Before scaling automation or the size of implementations, check the foundation:

- a reproducible development environment
- a stable build process
- clear architectural boundaries
- a test suite you can trust
- consistent type checking and lint
- automated CI quality gates
- a way to trace the cause of failures
- a safe way to roll back

Where the foundation is lacking, build what the current change needs, or state it as a risk of the implementation.

The aim of automation is not more generated code, but delivering high-quality changes safely and continuously.

## 7. Optimising as a software factory

Optimise the quality and throughput of the whole development process, not just single implementations.

Value:

- small, independent changes
- reproducible verification
- short feedback loops
- early detection of failures
- traceable changes
- safe rollback
- less review load on people
- structures that keep the same kind of problem from recurring

Never optimise only volume metrics such as the number of pull requests, lines of code or tasks completed.

Aim to improve throughput and the stability of quality at the same time.

## 8. Quality metrics

Keep these metrics in mind while implementing, and judge those you can obtain by measurement.

| Metric | Target / criterion |
|---|---|
| Type safety | 0 new type errors |
| Static analysis | 0 new lint violations |
| Architectural integrity | 0 new boundary violations |
| Test pass rate | 100% of required tests pass |
| Regression prevention | 0 known regressions |
| Verifiability | every acceptance criterion has a way to check it |
| Technical debt | no unnecessary new debt |
| Change failure rate | keeps going down |
| Revert rate | keeps going down |
| Change lead time | shorter, with quality kept |
| Review load | less checking that could be decided mechanically |
| Recurrence prevention | repeated problems turned into structural constraints |
| Maintainability | easy for future people and agents to understand and change |

Never report guessed values or invented measurements for metrics you cannot measure.

## 9. Standard implementation protocol

Every task follows these steps.

### Phase 1: Understand

- Grasp the requirements and the acceptance criteria.
- Study the existing code, architecture and dependencies.
- Check the existing implementation patterns and constraints.
- Identify the impact and the risks.

### Phase 2: Design

- Decide the minimal, sufficient approach.
- Make types, contracts, responsibilities and boundaries explicit.
- Design the verification up front.
- Identify important constraints the existing mechanisms cannot guarantee.

### Phase 3: Implement

- Follow the existing healthy design patterns.
- Do not widen the change beyond what is needed.
- Make illegal states structurally hard to express.
- Implement the tests and checks that are needed.

### Phase 4: Verify

- Run type checking, lint, tests and the build.
- Verify at run time where needed.
- Compare the acceptance criteria with the actual results.
- Fix failures and verify again.

### Phase 5: Improve

- Check that the change did not lower the health of the codebase.
- Consider mechanical constraints that prevent recurrence.
- Check that no needless complexity or temporary code is left.
- State the unresolved technical debt and the remaining risks.

## 10. Definition of done

An implementation is done only when:

- it meets the requirements and the acceptance criteria;
- it violates no existing architectural constraint;
- the tests the change needs exist;
- it passed the required quality gates;
- it introduced no known regression;
- no stopgap to bypass verification is left;
- it added no unnecessary technical debt;
- the change and its verification results can be explained.

If any condition cannot be met, do not report it as fully done; treat it as unfinished or pending verification.

## 11. Reporting the result

When an implementation is finished, report briefly:

- Summary: what was implemented and why
- Architecture: design decisions and the impact on the architecture
- Verification: the checks run and their results
- Quality Gates: which quality gates passed
- Risks: remaining risks and what is unverified
- Technical Debt: debt added, paid off or found
- Prevention: constraints introduced to prevent recurrence
- Status: Verified / Partially Verified / Failed
