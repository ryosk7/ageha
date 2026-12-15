"""`ageha improve`: the improvement bot works one open issue from the shared store (roadmap team/S9, D-0053, D-0054).

The architect drafts ONE small spec from the issue and the record; this code, not the model, checks and queues it.
Model output never runs a command and is written only under store.ROOT/improve/<issue id>/: a drafted spec with
`acceptance` commands is refused, since agentkit/task.py would run them in the worktree.
"""

from __future__ import annotations

from pathlib import Path

from . import agents, bots, fit, flow, hr, issues, queue, spec as specmod, store, task

WHO = "improve"
SCHEMA = {"type": "object", "additionalProperties": False, "required": ["decision", "spec", "reason"],
          "properties": {"decision": {"enum": ["spec", "none"]},
                         "spec": {"type": "string"},
                         "reason": {"type": "string"}}}
REFUSED_ACCEPTANCE = "refused: drafted spec has acceptance commands"
INSTRUCTION = """\
You are the improvement bot's designer. Draft ONE spec for the issue below, in this repository's spec format:
a YAML front matter block between '---' lines with `title` (one line), `roadmap` (name/S3, or leave it out),
`areas` and `allowed_paths` (relative path globs), and no `acceptance` key; then the sections `## Goal`,
`## What to change` (exact places: file, function, line), `## Guarantees` (G1, G2, ...) and `## Out of scope`.
Keep it small enough for one task (about 150 changed lines in one or two production files).
Answer decision "none" with a reason instead when the issue needs the person's decision or no code change.
"""


def issue_text(issue: issues.Issue) -> str:
    """The issue as a prompt section: id, kind, filer, title, body and history."""
    history = "\n".join(f"- {h.get('who')} {h.get('what')}: {h.get('text', '')}" for h in issue.history)
    return (f"# Issue {issue.id} ({issue.kind}, filed by {issue.filed_by})\n"
            f"Title: {issue.title}\n\n{issue.body}\n\nHistory:\n{history}\n")


def _prompt(issue: issues.Issue, now: float) -> str:
    record = "\n".join(flow.lines(flow.summary(store.all_tasks(), now - 7 * 86400), 7))
    return f"{INSTRUCTION}\n{issue_text(issue)}\n# The record, last 7 days\n{record}\n"


def run(repo: Path, now: float, dry_run: bool = False) -> str:
    """Work the oldest open issue that is neither an HR proposal (those are chief's) nor of a kind a bot owns (those
    are the bot's, agentkit/botwork.py); one line of outcome. A dry run takes, comments and queues nothing."""
    owned = {k for b in bots.all() for k in b.owns}
    open_ = [i for i in issues.all("open") if i.kind not in hr.PROPOSAL_KINDS and i.kind not in owned]
    if not open_:
        return "no open issue"
    issue = open_[0]

    def done(line: str) -> str:
        if not dry_run:
            issues.comment(issue.id, WHO, line)
        return line

    try:
        architect = task._available_cast().architect
    except fit.NoModel:
        architect = None
    if architect is None:
        return done("no architect in service")
    work = store.ROOT / "improve" / issue.id
    scratch = work / "scratch"
    scratch.mkdir(parents=True, exist_ok=True)
    try:
        answer = agents.judge_call(architect, "architect", repo, _prompt(issue, now), SCHEMA, work / "architect.log",
                                   scratch)
    except agents.AgentError as e:  # the issue stays open: a later run works it again
        return done(f"architect failed ({e.kind}): {issues.one_line(str(e))}")
    if not dry_run:  # taken only once the architect answered; every outcome below leaves it taken, saying why
        issues.take(issue.id, WHO)
    if answer.get("decision") != "spec":
        return done(f"none: {issues.one_line(str(answer.get('reason', '')))}")
    return done(queue_drafted(str(answer.get("spec", "")), work, repo, dry_run))


def queue_drafted(text: str, work: Path, repo: Path, dry_run: bool) -> str:
    """Check a drafted spec (it parses, has no `acceptance`, fits one task), write it to work/spec.md and queue it
    for `repo`; one line of outcome. A dry run queues nothing."""
    try:
        drafted = specmod.parse(text)
    except specmod.SpecError as e:
        return f"drafted spec does not parse: {issues.one_line(str(e))}"
    if drafted.acceptance:
        return REFUSED_ACCEPTANCE
    try:
        task.check_size(drafted, "")
    except SystemExit as e:
        return issues.one_line(str(e))
    path = work / "spec.md"
    tmp = work / ".spec.md.tmp"
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)
    if dry_run:
        return f"would queue: {drafted.title}"
    try:
        entry = queue.add(path, repo)
    except queue.QueueError as e:
        return f"not queued: {issues.one_line(str(e))}"
    return f"queued {entry['id']}: {drafted.title}"
