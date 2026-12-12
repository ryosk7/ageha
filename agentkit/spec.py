"""The task contract: a Markdown spec with a required YAML front matter header.

    ---
    title: Add integer division
    allowed_paths:        # globs, relative to the repo root; anything else needs a human
      - calc.py
      - test_calc.py
    acceptance:           # optional: commands the orchestrator wrote, run in the worktree after `make verify`;
      - python3 -m unittest /abs/path/outside/repo/test_accept.py   # never shown to the implementer
    roadmap: process/S5   # optional: the roadmap step this task implements (docs/roadmaps, agentkit/roadmap.py)
    areas: [pipeline]     # optional: the decision-ledger areas it touches (docs/decisions); default: all
    ---
    (free-form spec: goal, behaviour, acceptance criteria, edge cases, verification)
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import yaml

from . import decisions, roadmap


class SpecError(ValueError):
    pass


@dataclass(frozen=True)
class Spec:
    title: str
    allowed_paths: tuple[str, ...]
    body: str
    raw: str
    acceptance: tuple[str, ...] = ()
    guarantees: tuple[str, ...] = ()
    roadmap: str = ""                  # "name/S3", or "" when the task belongs to no roadmap
    areas: tuple[str, ...] = ()        # decision-ledger areas; () = every area

    @property
    def visible(self) -> str:
        """The spec as agents see it: without the hidden acceptance commands (an implementer that sees the
        evaluator optimizes for it)."""
        if not self.acceptance:
            return self.raw
        head, _, body = self.raw[4:].partition("\n---")
        kept, skipping = [], False
        for line in head.splitlines():
            if line.startswith("acceptance:"):
                skipping = True
                continue
            if skipping and (line.startswith((" ", "\t", "-")) or not line.strip()):
                continue
            skipping = False
            kept.append(line)
        return "---\n" + "\n".join(kept) + "\n---" + body


PERSONAL_ID = re.compile(r"\bP-[0-9]{4}\b")


def cites_personal(text: str) -> bool:
    """A personal (P-) ledger id appears: such text must not reach a spec, a reviewer, an event or a trace."""
    return PERSONAL_ID.search(text) is not None


def parse(text: str) -> Spec:
    personal = PERSONAL_ID.search(text)
    if personal:  # a spec reaches the implementer, every reviewer and the pull request
        raise SpecError(f"the spec cites {personal.group(0)}, a personal decision: those stay with the orchestrator "
                        "and the person; state the constraint itself without the private entry")
    if not text.startswith("---\n"):
        raise SpecError("spec must start with a '---' YAML front matter block (title, allowed_paths)")
    end = text.find("\n---", 4)
    if end < 0:
        raise SpecError("front matter is not closed with '---'")
    try:
        meta = yaml.safe_load(text[4:end]) or {}
    except yaml.YAMLError as e:
        raise SpecError(f"front matter is not valid YAML: {e}") from e
    if not isinstance(meta, dict):
        raise SpecError("front matter must be a mapping")
    unknown = set(meta) - {"title", "allowed_paths", "acceptance", "roadmap", "areas"}
    if unknown:
        raise SpecError(f"unknown front matter keys: {sorted(unknown)}")
    title = meta.get("title")
    if not isinstance(title, str) or not title.strip() or "\n" in title:
        raise SpecError("title must be a non-empty single-line string")
    paths = meta.get("allowed_paths")
    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p.strip() for p in paths):
        raise SpecError("allowed_paths must be a non-empty list of path globs")
    if any(p.startswith("/") or ".." in p.split("/") for p in paths):
        raise SpecError("allowed_paths must be relative to the repository root and stay inside it")
    acceptance = meta.get("acceptance", [])
    if not isinstance(acceptance, list) or not all(isinstance(c, str) and c.strip() for c in acceptance):
        raise SpecError("acceptance must be a list of shell commands")
    ref = meta.get("roadmap", "")
    if not isinstance(ref, str) or (ref and not roadmap.REF.match(ref)):
        raise SpecError("roadmap must look like name/S3 (a step in docs/roadmaps/name.md)")
    areas = meta.get("areas", [])
    if not isinstance(areas, list) or not all(a in decisions.AREAS for a in areas):
        raise SpecError(f"areas must be a list drawn from {list(decisions.AREAS)}")
    body = text[end + 4:].lstrip("\n")
    if not body.strip():
        raise SpecError("spec body is empty")
    return Spec(title.strip(), tuple(p.strip() for p in paths), body, text, tuple(c.strip() for c in acceptance),
                _guarantees(body), ref, tuple(areas))


_GUARANTEE_ID = re.compile(r"^\s*[-*]\s+\**(G[0-9]+)\**\s*[:.)]")


def _guarantees(body: str) -> tuple[str, ...]:
    """The guarantee ids declared in the body's single `## Guarantees` section, in declaration order.

    The section starts at a line that is exactly `## Guarantees` (trailing whitespace is fine) and ends at the
    next line starting with `## ` or the end of the body. Inside it, a declaration is a line like
    `- G1: ...`, `* **G2**: ...` or `- G3. ...`; other lines (continuations, prose) are ignored. Every line
    inside a fenced code block (from a line whose stripped text starts with ``` to the next such line) is
    skipped, so examples in a fence never declare anything. Only ``` fences are recognised: a `## Guarantees`
    inside a ~~~ fence still counts. A declaration-looking line outside the section is not a guarantee.
    SpecError when a `## Guarantees` section exists but declares no id, when there is more than one
    `## Guarantees` section, or when an id is declared twice.
    """
    ids: list[str] = []
    in_fence = in_section = False
    sections = 0
    for line in body.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if line.rstrip() == "## Guarantees":
            sections += 1
            in_section = True
            continue
        if in_section and line.startswith("## "):
            in_section = False
            continue
        if not in_section:
            continue
        m = _GUARANTEE_ID.match(line)
        if m and m.group(1) not in ids:
            ids.append(m.group(1))
        elif m:
            raise SpecError(f"guarantee {m.group(1)} is declared twice")
    if sections > 1:
        raise SpecError("more than one '## Guarantees' section")
    if sections == 1 and not ids:
        raise SpecError("the '## Guarantees' section declares no guarantee ids")
    return tuple(ids)


# ---------------------------------------------------------------- size and stages (roadmap team/S5)

SIZE_KINDS = ("guarantees", "lines", "stages")
_STAGE = re.compile(r"^#{2,4} (Stage|Phase)\b")
_FENCE = re.compile(r"^\s*(`{3,})")


def stages(body: str) -> int:
    """Stage headings (`## Stage 1`, `### Phase 2: ...`) outside code fences. A fence is opened by a line
    starting with three or more backticks and closed only by a line starting with at least as many: a shorter
    run inside it is content, so a four-backtick example may quote stage headings and a nested ``` fence."""
    n, fence = 0, 0
    for line in body.splitlines():
        run = _FENCE.match(line)
        if run:
            if fence and len(run.group(1)) >= fence:
                fence = 0  # a closing fence (a longer run also closes)
            elif not fence:
                fence = len(run.group(1))
        elif not fence and _STAGE.match(line):
            n += 1
    return n


def size_problems(spec: Spec) -> list[str]:
    """Why the spec is too big for one task: one string per problem, starting with its kind (SIZE_KINDS) and a
    colon, naming the count and the limit (the tunables spec_max_guarantees, spec_max_lines, spec_max_stages)."""
    from . import tunables
    problems = []
    limit = tunables.value("spec_max_guarantees")
    if len(spec.guarantees) > limit:
        problems.append(f"guarantees: {len(spec.guarantees)} guarantees, limit {limit}")
    limit, n = tunables.value("spec_max_lines"), len(spec.body.splitlines())
    if n > limit:
        problems.append(f"lines: {n} body lines, limit {limit}")
    limit, n = tunables.value("spec_max_stages"), stages(spec.body)
    if n > limit:
        problems.append(f"stages: {n} stage headings, limit {limit}; split into one task per stage")
    return problems


def size_kinds(problems: list[str]) -> list[str]:
    """The sorted kinds of the size problems among `problems` (other problems never start with a kind)."""
    return sorted({k for p in problems for k in SIZE_KINDS if p.startswith(k + ": ")})


# ---------------------------------------------------------------- amendments (roadmap lifecycle/S1)

# Sections the architect may add to but never take from: they hold what the task is for (D-0045).
KEPT_SECTIONS = ("Goal", "Guarantees", "Must not")


def section(body: str, heading: str) -> str:
    """The text of the body's `## <heading>` section (up to the next `## ` line), "" when absent."""
    out, inside = [], False
    for line in body.splitlines():
        if line.startswith("## "):
            inside = line[3:].strip() == heading
            continue
        if inside:
            out.append(line)
    return "\n".join(out)


def _norm(text: str) -> str:
    return " ".join(text.split())


def amend(old: Spec, allowed_paths: list[str], body: str) -> Spec:
    """The spec with the architect's allowed_paths and body; every other front matter key (title, the hidden
    acceptance commands, roadmap, areas) is kept from `old`. SpecError when the result is not a valid spec."""
    meta = yaml.safe_load(old.raw[4:old.raw.find("\n---", 4)]) or {}
    meta["allowed_paths"] = list(allowed_paths)
    head = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True)
    return parse("---\n" + head + "---\n\n" + body.strip() + "\n")


def amendment_problems(old: Spec, new: Spec) -> list[str]:
    """What an amendment took away from the task's purpose: a line of a kept section that is no longer a whole
    line of that section (only whitespace inside it may change: a prefix such as "Never" changes its meaning),
    or a declared guarantee that disappeared."""
    problems = []
    for name in KEPT_SECTIONS:
        now = {_norm(x) for x in section(new.body, name).splitlines()}
        for line in section(old.body, name).splitlines():
            if line.strip() and _norm(line) not in now:
                problems.append(f"'## {name}' lost: {line.strip()[:120]}")
    lost = [g for g in old.guarantees if g not in new.guarantees]
    if lost:
        problems.append(f"guarantees removed: {', '.join(lost)}")
    return problems


def grounded(quote: str, text: str) -> bool:
    """A finding's quote really occurs in `text` (whitespace-insensitive, at least a few words long)."""
    q = _norm(quote)
    return len(q) >= 8 and q in _norm(text)
