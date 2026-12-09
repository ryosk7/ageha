"""The task contract: a Markdown spec with a required YAML front matter header.

    ---
    title: Add integer division
    allowed_paths:        # globs, relative to the repo root; anything else needs a human
      - calc.py
      - test_calc.py
    acceptance:           # optional: commands the orchestrator wrote, run in the worktree after `make verify`;
      - python3 -m unittest /abs/path/outside/repo/test_accept.py   # never shown to the implementer
    ---
    (free-form spec: goal, behaviour, acceptance criteria, edge cases, verification)
"""

from __future__ import annotations

from dataclasses import dataclass

import yaml


class SpecError(ValueError):
    pass


@dataclass(frozen=True)
class Spec:
    title: str
    allowed_paths: tuple[str, ...]
    body: str
    raw: str
    acceptance: tuple[str, ...] = ()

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


def parse(text: str) -> Spec:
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
    unknown = set(meta) - {"title", "allowed_paths", "acceptance"}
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
    body = text[end + 4:].lstrip("\n")
    if not body.strip():
        raise SpecError("spec body is empty")
    return Spec(title.strip(), tuple(p.strip() for p in paths), body, text, tuple(c.strip() for c in acceptance))
