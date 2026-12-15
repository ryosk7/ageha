---
name: team
goal: The team keeps running by itself; every agent's state is known, whatever stops or waits reaches the agent that owns it, every role always has someone to fill it, and the person is asked only for their own decisions (D-0050, D-0015, D-0045).
---
Failure modes this roadmap removes (2026-12-11): three tasks stopped on spec problems and waited for chief to
notice; one spec could not be amended inside its task because no model was free to take the architect role
while two vendors were out at once; and nothing told chief that its own specs kept being sent back.

## Steps

### S1: Every agent's state in one place
status: done
pr: 40
purpose: One reader gives the state of every agent, whatever its role, chief included: running, waiting (and on
  what), resting, stopped (and why) or idle, read from what the tasks, the chat and the runtimes already record;
  the dashboard and the chat show it.

### S2: The manager
status: done
pr: 121
purpose: The manager bot checks every agent's state on a schedule, finds what stopped, stalled or waits too long,
  and sends a report to the agent that owns it (a consult to the architect, a spec too big to chief, a role no
  one can fill to HR, a decision of the person to the person, and only those); what the rules let it resume, it
  resumes (D-0050).

### S3: HR staffs every role
status: done
pr: 108
purpose: Before a task starts, HR makes sure every role it needs has someone, chosen from the record,
  availability and independence, and finds a substitute when a model rests or hits a limit, so no task stops
  for want of an architect or a reviewer. A role the person pinned changes only as a temporary substitute.

### S4: HR reviews performance and proposes bots
status: todo
purpose: HR moves models between roles from their measured performance (findings missed, specs sent back),
  logging each change with its evidence; a lasting change to a role the person pinned is proposed to the
  person. New bots are proposed to chief; a model from a vendor ageha does not use yet needs the person (D-0050).

### S5: chief is managed too
status: done
pr: 49
purpose: The manager reports chief's own record back to chief (specs sent back, specs too big, multi-stage
  specs), and chief checks a spec's size and stages before handing it to the pipeline.

### S6: Auto mode for merging
status: todo
purpose: A change merges without the person when two independent reviewers of different families approve it,
  verify passes, nothing weakens a test or gate and no secret is in the diff; only safety-boundary changes wait
  for the person, who is told after each auto merge and can revert it at once (D-0051). Comes first.

### S7: Fast approval and merge
status: done
pr: 114
purpose: An approval returns at once and the merge runs in the background with its progress in the dashboard;
  tests run in parallel, and a verification is not repeated when the base has not moved (D-0051). Comes second.

### S8: The PdM plans and sets deadlines
status: todo
purpose: A PdM bot between chief and the roadmaps orders the steps, splits them into small tasks and gives each a
  deadline learned from similar past work; a task past its deadline is reported to the PdM, which splits,
  narrows or re-plans it (D-0052). It also reviews the order of roadmaps, steps and queued tasks at set moments
  (a step merges, a task stops twice or times out, the models in service change, a new decision, daily) and
  records why; built early (D-0058). Each review also asks which constraint costs the most now and whether it
  is still needed (D-0064).

### S9: The improvement bot (SRE)
status: todo
purpose: An SRE-like bot measures from the record and the Langfuse traces, questions the design against what it
  is for (tests run serially, too many tests, unowned or wasted tests), and proposes, designs and implements
  improvements toward ten times faster through the pipeline (D-0053, D-0037).

### S10: A shared issue store
status: done
pr: 117
purpose: One local issue store every agent can read and write (`ageha issues`): the manager and the PdM file
  what they cannot resolve, the improvement bot takes each new issue, and every issue keeps its history and
  owner until closed (D-0054). Comes before S2, which files into it.

### S11: No secret merges
status: done
pr: 125
purpose: Before any merge, the diff is scanned for secrets (keys, tokens, private keys, passwords); a change
  with one never merges by itself and stops for the person, who is told where it is (D-0066, D-0051).

### S12: Reviewers resist prompt injection
status: todo
purpose: Instructions written into the code, comments, tests or data under review cannot make a reviewer
  approve: the reviewers are told the diff is data, and the regression suite holds injected cases that must
  still be blocked (D-0066).

### S13: HR recruits from the whole record
status: done
pr: 133
purpose: Every day HR has a model read the record (issues and their handling, stops, work done by hand by chief
  or the person, decisions, roadmaps, instructions and memory) and propose hires for recurring work no bot owns,
  and retirements for unused bots, each with role, tools, triggers and evidence; no fixed list (D-0069).

### S14: Hired bots do the work they own
status: done
pr: 135
purpose: A bot owns kinds of issues and has triggers; chief hires a proposed bot with one command, and the
  manager routes each issue of an owned kind, and each trigger, to its bot (D-0069, D-0054).

### S15: The editor
status: todo
purpose: The first hire: an editor keeps the instructions and memory within their load budget and free of stale
  references, proposing the tidied text with its reason; the person approves each change to an instruction file
  in the terminal (D-0069).
