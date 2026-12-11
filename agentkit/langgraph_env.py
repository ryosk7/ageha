"""LangGraph venv bootstrap and LangSmith tracing guard (standard library only).

This module is imported by bin/ageha and bin/agent-task before any third-party package
(PyYAML, rich, LangGraph) is loaded, so it must import only from the Python standard library.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DEFAULT_VENV_REL = Path(".local/share/ageha/venv")
MISSING_VENV_MSG = "ageha: LangGraph is not installed; run `ageha setup` first"

AGENTKIT_VENV_COMMANDS = frozenset({"run", "resume", "approve"})
AGEHA_VENV_COMMANDS = frozenset({"run", "resume", "approve", "recheck", "compete", "council"})

TRACING_VARS = (
    "LANGSMITH_TRACING",
    "LANGSMITH_TRACING_V2",
    "LANGCHAIN_TRACING_V2",
    "LANGCHAIN_TRACING",
)


def venv_dir() -> Path:
    """The `ageha setup` virtualenv directory ($AGEHA_VENV, default ~/.local/share/ageha/venv)."""
    return Path(os.environ.get("AGEHA_VENV") or Path.home() / DEFAULT_VENV_REL)


def venv_python(venv: Path | None = None) -> Path:
    """The Python interpreter inside the virtualenv."""
    return (venv if venv is not None else venv_dir()) / "bin" / "python"


def _human_terminal() -> bool:
    """Same predicate as agentkit.human.human_terminal(), kept stdlib-only here."""
    return sys.stdin.isatty() and sys.stdout.isatty() and "CLAUDECODE" not in os.environ


def needs_venv(entry: str, argv: list[str]) -> bool:
    """Whether `entry` (`agentkit.cli` or `ageha.cli`) with `argv` reaches the pipeline or council."""
    if entry == "agentkit.cli":
        return bool(argv) and argv[0] in AGENTKIT_VENV_COMMANDS
    if entry == "ageha.cli":
        if argv:
            return argv[0] in AGEHA_VENV_COMMANDS
        return _human_terminal()
    raise ValueError(f"unknown launcher entry: {entry!r}")


def in_venv(venv: Path | None = None) -> bool:
    """True when the running interpreter itself is the venv's (checked via sys.prefix, never an env flag)."""
    target = venv if venv is not None else venv_dir()
    return os.path.realpath(sys.prefix) == os.path.realpath(str(target))


def disable_langsmith() -> None:
    """Force LangSmith tracing off before LangGraph is imported (Langfuse is the tracer)."""
    for var in TRACING_VARS:
        os.environ[var] = "false"
    mod = sys.modules.get("langsmith.utils")
    if mod is not None and hasattr(mod, "get_env_var") and hasattr(mod.get_env_var, "cache_clear"):
        mod.get_env_var.cache_clear()


def _fail_missing() -> None:
    print(MISSING_VENV_MSG, file=sys.stderr)
    raise SystemExit(1)


def bootstrap(entry: str, argv: list[str], reexeced: bool = False) -> None:
    """Ensure pipeline/council commands run under the `ageha setup` venv before any third-party import."""
    if not needs_venv(entry, argv):
        return
    venv = venv_dir()
    if in_venv(venv):
        if importlib.util.find_spec("langgraph") is None or importlib.util.find_spec("yaml") is None:
            _fail_missing()
        disable_langsmith()
        return
    py = venv_python(venv)
    if reexeced or not py.is_file():
        _fail_missing()
    code = (
        "import sys; sys.path.insert(0, sys.argv.pop(1)); "
        f"from agentkit.langgraph_env import bootstrap; bootstrap({entry!r}, sys.argv[1:], reexeced=True); "
        f"from {entry} import main; sys.exit(main())"
    )
    os.execv(str(py), [str(py), "-I", "-c", code, str(REPO), *argv])
