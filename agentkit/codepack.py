"""The code a spec names, packed for the implementer's first prompt (roadmap team/S9).

A spec names the places to change as a Python file path followed by a function or class name. `pack` hands the
source of those top-level definitions to the implementer up front, so it starts editing instead of searching.
`changed` packs a change for a local reviewer: the diff and the top-level definitions it touches.
"""

from __future__ import annotations

import ast
import io
import re
import subprocess
import tokenize
from pathlib import Path

from . import tunables

_SECTIONS = ("## What to change", "## Tests to change")
_FALLBACK = "## What to build"
_PATH = r"[A-Za-z0-9_./-]+\.py"
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*", re.ASCII)  # only ASCII names are looked up
# a code span (backticks paired left to right on one line) or a plain path outside one
# a plain path ends where the path characters end (a sentence's full stop may follow, not `.bak` or `-old`)
_TOKEN = re.compile(rf"`(?P<span>[^`\n]*)`|(?<![A-Za-z0-9_./-])(?P<path>{_PATH})(?![A-Za-z0-9_/-]|\.[A-Za-z0-9_./-])")


def _tokens(text: str, start: int, end: int):
    """(start, end, kind, value) for each path ("path") and name ("name") in text[start:end]. A code span is a
    path when its whole content is one, a name when it is an ASCII identifier
    (`[A-Za-z_][A-Za-z0-9_]*`, nothing more: not `name()`), and nothing otherwise."""
    for m in _TOKEN.finditer(text, start, end):
        if m.group("path") is not None:
            yield m.start(), m.end(), "path", m.group("path")
            continue
        span = m.group("span")
        if re.fullmatch(_PATH, span):
            yield m.start(), m.end(), "path", span
            continue
        if _NAME.fullmatch(span):
            yield m.start(), m.end(), "name", span


def _section_spans(text: str) -> list[tuple[int, int]]:
    """Character spans of the sections that name the places to change; a heading may go on after its title
    ("## What to change (exact places)")."""
    heads = [(m.start(), m.group(1).strip()) for m in re.finditer(r"^(## .*)$", text, re.M)]
    spans: dict[str, list[tuple[int, int]]] = {title: [] for title in (*_SECTIONS, _FALLBACK)}
    for i, (start, head) in enumerate(heads):
        end = heads[i + 1][0] if i + 1 < len(heads) else len(text)
        for title in spans:
            if head == title or head.startswith(title + " "):
                spans[title].append((start, end))
    return spans[_SECTIONS[0]] + spans[_SECTIONS[1]] or spans[_FALLBACK]


def _mentions(text: str) -> list[tuple[str, str]]:
    """(path, name) pairs in order of first mention, each once. A name pairs only with the nearest path before
    it in its section, and only when that path is on the name's line or the line before."""
    found: list[tuple[int, str, str]] = []
    for start, end in _section_spans(text):
        path, path_line = None, -2
        for pos, _, kind, value in _tokens(text, start, end):
            line = text.count("\n", 0, pos)
            if kind == "path":
                path, path_line = value, line
            elif path is not None and line - path_line <= 1:
                found.append((pos, path, value))
    # a bare `path/file.py` `name` pair, anywhere in the spec: two code spans with only spaces between
    prev = None
    for pos, stop, kind, value in _tokens(text, 0, len(text)):
        if kind == "name" and prev and prev[2] == "path" and text[prev[0]] == "`" \
                and not text[prev[1]:pos].strip(" \t"):
            found.append((pos, prev[3], value))
        prev = (pos, stop, kind, value)
    seen, out = set(), []
    for _, path, name in sorted(found):
        if (path, name) not in seen:
            seen.add((path, name))
            out.append((path, name))
    return out


def _resolve(path: Path) -> Path | None:
    """The real path, or None when it cannot be resolved (a symlink cycle)."""
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return None


def _source(worktree: Path, path: str, name: str, parsed: dict) -> str | None:
    """`# path:line` and the source of the top-level function or class `name`, or None when there is none."""
    if path not in parsed:
        parsed[path] = None
        root = worktree.resolve()
        f = _resolve(root / path)
        if f is not None and f.is_relative_to(root) and f.is_file():
            try:
                raw = f.read_bytes()
                # decoded as the file declares (`# coding:`, a BOM), line endings kept as they are in the file
                src = raw.decode(tokenize.detect_encoding(io.BytesIO(raw).readline)[0])
                parsed[path] = (src, ast.parse(src))
            except (OSError, UnicodeDecodeError, LookupError, SyntaxError, ValueError):
                pass
    if parsed[path] is None:
        return None
    src, tree = parsed[path]
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == name:
            first = node.lineno
            if node.decorator_list:  # a decorated definition begins at the line of its first decorator's `@`
                # the decorator's expression may start lines below its `@` (`@(` and the expression on the next
                # line); between them are only brackets, comments and blank lines, none of which begins with `@`
                lines = re.split(r"\r\n|\r|\n", src)  # the line breaks the parser counts (not a form feed)
                first = node.decorator_list[0].lineno
                while first > 1 and not lines[first - 1].lstrip().startswith("@"):
                    first -= 1
                node = ast.Pass(lineno=first, col_offset=0, end_lineno=node.end_lineno,
                                end_col_offset=node.end_col_offset)
            segment = ast.get_source_segment(src, node)
            return None if segment is None else f"# {path}:{first}\n{segment}"
    return None


def pack(spec_text: str, worktree: Path, limit: int) -> str:
    """The source of the top-level functions and classes the spec names, in order of first mention, at most
    `limit` characters; the ones over the limit follow, after a blank line, as `path:name`, one per line.
    "" when nothing matched."""
    parsed: dict = {}
    seen: set = set()
    kept: list[str] = []
    left: list[str] = []
    size = 0
    for path, name in _mentions(spec_text):
        key = (_resolve(worktree / path) or path, name)  # two spellings of one file are one file
        if key in seen:
            continue
        seen.add(key)
        block = _source(worktree, path, name, parsed)
        if block is None:
            continue
        added = len(block) + (2 if kept else 0)
        if left or size + added > limit:
            left.append(f"{path}:{name}")
            continue
        kept.append(block)
        size += added
    out = "\n\n".join(kept)
    if left:  # the list of left-out names (with the blank line that opens it) is the only text over `limit`
        out += ("\n\n" if out else "") + "\n".join(left)
    return out


def _git(worktree: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(worktree), *args], capture_output=True, check=True).stdout


def _changed_lines(worktree: Path, base: str) -> dict[str, set[int]]:
    """Path -> the HEAD line numbers added or changed since the merge base, for each changed `.py` file."""
    out: dict[str, set[int]] = {}
    path = None
    # explicit prefixes: the parse below must not depend on the user's diff.noprefix or diff.mnemonicPrefix
    raw = _git(worktree, "-c", "core.quotePath=false", "diff", "-U0", "--no-color", "--src-prefix=a/",
               "--dst-prefix=b/", f"{base}...HEAD")
    for line in raw.decode("utf-8", "replace").splitlines():
        if line.startswith("+++ "):
            name = line[6:].rstrip("\t")  # git ends the name with a tab when it holds a space
            path = name if line.startswith("+++ b/") and name.endswith(".py") else None
        elif line.startswith("@@") and path is not None:
            m = re.match(r"@@ -\S+ \+(\d+)(?:,(\d+))? @@", line)
            if m:
                start, count = int(m.group(1)), int(m.group(2) or 1)
                out.setdefault(path, set()).update(range(start, start + count))
    return out


def _touched(worktree: Path, path: str, lines: set[int]) -> list[str]:
    """`### path: name` and the source of each top-level function or class of the HEAD version of `path` whose
    span (from its first decorator) holds one of `lines`; [] when the file cannot be read or parsed."""
    try:
        raw = _git(worktree, "show", f"HEAD:{path}")
        src = raw.decode(tokenize.detect_encoding(io.BytesIO(raw).readline)[0])
        tree = ast.parse(src)
    except (subprocess.CalledProcessError, UnicodeDecodeError, LookupError, SyntaxError, ValueError):
        return []
    blocks = []
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        first = min([node.lineno] + [d.lineno for d in node.decorator_list])
        if not any(first <= n <= node.end_lineno for n in lines):
            continue
        span = ast.Pass(lineno=first, col_offset=0, end_lineno=node.end_lineno, end_col_offset=node.end_col_offset)
        segment = ast.get_source_segment(src, span)
        if segment is not None:
            blocks.append(f"### {path}: {node.name}\n{segment}")
    return blocks


def changed(worktree: Path, base: str, limit: int) -> str:
    """The output of `git diff base...HEAD`, then the source of every top-level function or class of a changed
    `.py` file whose span holds an added or changed line, each under `### path: name`. At most `limit`
    characters: the diff counts towards it and is cut at a line boundary, with a note that counts too, when it
    alone is longer; the
    definitions that do not fit are left out from the first one that does not, and a last line
    `(truncated: N more definitions)` says how many."""
    diff = _git(worktree, "diff", "--no-color", f"{base}...HEAD").decode("utf-8", "replace")
    if len(diff) > limit:
        note = "(diff truncated: run `git diff` for the rest)\n"
        cut = diff.rfind("\n", 0, max(limit - len(note), 0))
        diff = diff[:cut + 1] + note
    blocks = [b for path, lines in sorted(_changed_lines(worktree, base).items())
              for b in _touched(worktree, path, lines)]
    out, size = [diff.rstrip("\n")], len(diff)
    for i, block in enumerate(blocks):
        if size + 2 + len(block) > limit:
            out.append(f"(truncated: {len(blocks) - i} more definitions)")
            break
        out.append(block)
        size += 2 + len(block)
    return "\n\n".join(out)


def for_reviewer(model, worktree: Path, base: str) -> str:
    """What a reviewer's prompt gets appended: for a model whose data stays on this machine (`egress` False) the
    diff and the changed functions, so a slow local reviewer starts reviewing instead of exploring; "" for any
    other model, which never receives packed code."""
    if getattr(model, "egress", True) is not False:
        return ""
    return ("\n\nThe diff and the changed functions, packed for you (read more only where needed):\n"
            + changed(worktree, base, tunables.value("codepack_chars")))
