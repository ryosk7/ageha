---
name: models
goal: ageha learns every endpoint's limits from what the CLIs and servers report and tunes itself, in any environment, without configuring servers (D-0007, D-0008, D-0033).
---
## Steps

### S1: Observe
status: done
pr: 15
purpose: Turn each call's report (usage, stated limits, overflow and rate-limit errors) into observations
  kept per scope; no decisions yet.

### S2: Wire into the runtimes
status: done
pr: 25
purpose: Every call records its observation; `ageha models` shows what has been seen per endpoint.

### S3: Adaptive admission
status: done
pr: 67
purpose: Calls to one endpoint wait their turn across ageha processes; the allowed concurrency drops on
  overflow under load and grows back after successes.

### S4: Size work to learned limits
status: done
pr: 113
purpose: Task size and compaction follow the learned context window rather than a CLI's guess.
