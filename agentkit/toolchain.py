"""The toolchain a repository uses, found from its version files and the executables on PATH (environment/S2,
D-0067): which directories under $HOME the implementer's sandbox must read, and which bin directories go first on
its PATH. Nothing outside $HOME is listed (it is readable already); $HOME itself, its ancestors, the secret
locations and the generic ~/.local, ~/.local/share and ~/.local/state never are, except an install a version file
names."""
from __future__ import annotations

import fnmatch
import os
import re
import shutil
import tomllib
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Toolchain:
    read: tuple[str, ...] = ()
    path: tuple[str, ...] = ()


# Where a version manager installs (tool, version), relative to $HOME; first existing one wins. A `*` is a glob.
LAYOUTS = {
    "ruby": (".local/share/rv/rubies/ruby-{v}", ".rbenv/versions/{v}", ".rubies/ruby-{v}",
             ".local/share/mise/installs/ruby/{v}", ".asdf/installs/ruby/{v}"),
    "node": (".nvm/versions/node/v{v}", ".local/share/fnm/node-versions/v{v}/installation",
             ".local/share/mise/installs/node/{v}", ".asdf/installs/nodejs/{v}", ".volta/tools/image/node/{v}"),
    "python": (".pyenv/versions/{v}", ".local/share/mise/installs/python/{v}", ".local/share/uv/python/cpython-{v}*"),
}
# Files at the repository root that say a tool is used, and the executables then looked up on PATH.
SIGNALS = (("Gemfile", ("ruby", "bundle")), ("package.json", ("node", "npm", "npx")),
           ("pyproject.toml", ("python3",)), ("requirements.txt", ("python3",)), ("go.mod", ("go",)),
           ("Cargo.toml", ("cargo",)))
TOOL_OF = {"ruby": "ruby", "bundle": "ruby", "node": "node", "npm": "node", "npx": "node"}
ALIASES = {"nodejs": "node"}
CACHES = {"ruby": (".gem", ".bundle"), "node": (".npm",)}
# A version is a plain name: no path separator, no glob character, no leading dot.
VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")


def _version(raw: str, tool: str) -> str | None:
    v = raw.strip()
    v = v.removeprefix("ruby-") if tool == "ruby" else v.removeprefix("v") if tool == "node" else v
    return v if VERSION.fullmatch(v) else None


def _first_line(p: Path) -> str:
    for line in p.read_text(errors="replace").splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            return line
    return ""


def versions(repo: Path) -> list[tuple[str, str]]:
    """(tool, version) pairs the repository's version files name, in file order; unreadable files are skipped."""
    found: list[tuple[str, str | None]] = []
    for name, tool in ((".ruby-version", "ruby"), (".node-version", "node"), (".nvmrc", "node"),
                       (".python-version", "python")):
        try:
            found.append((tool, _version(_first_line(repo / name), tool)))
        except (OSError, UnicodeError):
            pass
    try:
        for line in (repo / ".tool-versions").read_text(errors="replace").splitlines():
            words = line.split("#", 1)[0].split()
            if len(words) >= 2:
                tool = ALIASES.get(words[0], words[0])
                found.append((tool, _version(words[1], tool)))
    except (OSError, UnicodeError):
        pass
    for name in ("mise.toml", ".mise.toml"):
        try:
            tools = tomllib.loads((repo / name).read_text(errors="replace")).get("tools", {})
        except (OSError, UnicodeError, tomllib.TOMLDecodeError):
            continue
        for tool, v in tools.items() if isinstance(tools, dict) else ():
            tool = ALIASES.get(tool, tool)
            v = v[0] if isinstance(v, list) and v else v.get("version") if isinstance(v, dict) else v
            if isinstance(v, str):
                found.append((tool, _version(v, tool)))
    return [(t, v) for t, v in found if t in LAYOUTS and v]


def _install(home: Path, tool: str, v: str) -> Path | None:
    for layout in LAYOUTS[tool]:
        rel = layout.format(v=v)
        hits = sorted(home.glob(rel)) if "*" in rel else [home / rel]
        for p in hits:
            if p.is_dir():
                return p
    return None


def _forbidden(p: Path, home: Path) -> bool:
    """Outside home, home or an ancestor of it, or at or under a SECRET_PATHS location (as _venv_read_paths)."""
    from .runtimes import SECRET_PATHS  # runtimes imports this module
    if not p.is_relative_to(home) or p == home:
        return True
    globs = [s.removeprefix("**/") for s in SECRET_PATHS if s.startswith("**/")]
    places = [home / s.removeprefix("~/").removesuffix("/**") for s in SECRET_PATHS if s.startswith("~/")]
    return any(p.is_relative_to(q) for q in places) or any(fnmatch.fnmatchcase(c, g) for c in p.parts for g in globs)


def detect(repo: Path, env: dict) -> Toolchain:
    home = Path(env.get("HOME") or Path.home())
    real_home = Path(os.path.realpath(home))

    def rebase(p: Path) -> Path:  # a resolved path inside a symlinked home is named under home
        return home / p.relative_to(real_home) if p.is_relative_to(real_home) and not p.is_relative_to(home) else p

    generic = (home / ".local", home / ".local/share", home / ".local/state")

    def allowed(p: Path, named: bool) -> bool:
        return not _forbidden(p, home) and (named or not (p == generic[0]
                                                          or any(p.is_relative_to(g) for g in generic[1:])))

    # (dir to read, its bin or None, order on PATH): version-file installs first, then what PATH resolves, in the
    # order of the PATH entry it was found in, so a prepended bin never shadows one that resolved before it.
    # A bin whose dir is not readable (outside home: already on PATH, or dropped) is not prepended.
    found: list[tuple[Path, Path | None, int]] = []
    used: set[str] = set()
    for tool, v in versions(repo):
        if (d := _install(home, tool, v)) is not None and allowed(d, True):
            found.append((d, d / "bin" if (d / "bin").is_dir() else None, -1))
            used.add(tool)
    entries = env.get("PATH", "").split(os.pathsep)
    names = [n for f, ns in SIGNALS if (repo / f).exists() for n in ns]
    for name in dict.fromkeys(names):
        hit = next(((i, f) for i, e in enumerate(entries) if e and (f := shutil.which(name, path=e))), None)
        if hit is None:
            continue
        b = rebase(Path(os.path.realpath(hit[1])).parent)
        d = b if b.parent == generic[0] else b.parent
        if b.name == "bin" and allowed(d, False):
            found.append((d, b, hit[0]))
            used.add(TOOL_OF.get(name, name))
    found.sort(key=lambda x: x[2])
    read = [d for d, _, _ in found]
    for tool in sorted(used):
        read += [home / c for c in CACHES.get(tool, ()) if (home / c).is_dir() and allowed(home / c, False)]
    path = [b for _, b, _ in found if b is not None]
    return Toolchain(tuple(dict.fromkeys(map(str, read))), tuple(dict.fromkeys(map(str, path))))
