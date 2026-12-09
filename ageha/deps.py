"""ageha deps: pinned external dependencies, and validated upgrades.

  ageha deps                         pinned vs installed (exit 1 on drift)
  ageha deps try NAME==VERSION       install into a throwaway venv and run the tests that use it
  ageha deps try NAME==VERSION --apply   ... and, if they pass, write the new pin to deps.json and run setup

Why: an unreviewed upgrade of a tool the harness drives (LangGraph, workmux) changes behaviour under every task.
Upgrades happen only here, after the dependent tests pass against the new version; the deps.json change is then
a normal commit the user reviews. workmux and uv are checked, never upgraded automatically.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from agentkit.text import say

from . import setup

# tests that exercise each pinned Python package (run with the candidate venv)
DEPENDENT_TESTS = {"langgraph": ["test_council"], "langgraph-checkpoint-sqlite": ["test_council"]}


def installed_python() -> dict[str, str | None]:
    pins = setup.deps()["python"]
    py = setup.venv_python()
    if not py.is_file():
        return {n: None for n in pins}
    code = ("import json, importlib.metadata as m\nout = {}\nfor n in %r:\n    try: out[n] = m.version(n)\n"
            "    except m.PackageNotFoundError: out[n] = None\nprint(json.dumps(out))" % sorted(pins))
    p = subprocess.run([str(py), "-c", code], capture_output=True, text=True)
    return json.loads(p.stdout) if p.returncode == 0 else {n: None for n in pins}


def installed_tool(name: str) -> str | None:
    if not shutil.which(name):
        return None
    out = subprocess.run([name, "--version"], capture_output=True, text=True).stdout.split()
    return out[1] if len(out) > 1 else None


def status() -> list[tuple[str, str, str | None]]:
    d = setup.deps()
    have = installed_python()
    rows = [(n, v, have.get(n)) for n, v in sorted(d["python"].items())]
    rows += [(n, v, installed_tool(n)) for n, v in sorted(d["tools"].items())]
    return rows


def try_upgrade(requirement: str, apply: bool) -> int:
    name, _, version = requirement.partition("==")
    pins = setup.deps()
    if name not in pins["python"] or not version:
        print(say("Give a package from python in deps.json, as NAME==VERSION: {packages}",
                  packages=sorted(pins["python"])), file=sys.stderr)
        return 2
    uv = shutil.which("uv")
    if not uv:
        print(say("uv is not installed."), file=sys.stderr)
        return 2
    want = {**pins["python"], name: version}
    with tempfile.TemporaryDirectory(prefix="ageha-deps-") as tmp:
        venv = Path(tmp) / "venv"
        env = {**os.environ, "UV_PYTHON_DOWNLOADS": "never"}
        subprocess.run([uv, "venv", "-q", "--python", "/usr/bin/python3", str(venv)], check=True, env=env)
        p = subprocess.run([uv, "pip", "install", "-q", "--python", str(venv / "bin/python"),
                            *[f"{n}=={v}" for n, v in sorted(want.items())]], capture_output=True, text=True, env=env)
        if p.returncode != 0:
            print(say("Install failed:\n{stderr}", stderr=p.stderr[-800:]))
            return 1
        tests = DEPENDENT_TESTS.get(name, [])
        t = subprocess.run([sys.executable, "-m", "unittest", "-q", *tests], cwd=setup.REPO / "tests",
                           capture_output=True, text=True, env={**os.environ, "AGEHA_VENV": str(venv)})
        tail = "\n".join(t.stderr.strip().splitlines()[-3:])
        if t.returncode != 0 or "skipped" in tail:  # a skipped test did not run against the candidate
            print(say("Tests failed with {requirement} ({tests}):\n{stderr}", requirement=requirement,
                      tests=", ".join(tests), stderr=t.stderr[-1500:]))
            return 1
    print(say("Tests passed with {requirement} ({tests}: {summary}).", requirement=requirement, tests=", ".join(tests),
              summary=tail.splitlines()[-1] if tail else "OK"))
    if not apply:
        print(say("To adopt it, add --apply. Commit the deps.json change and have it reviewed."))
        return 0
    data = json.loads((setup.REPO / "deps.json").read_text())
    data["python"][name] = version
    (setup.REPO / "deps.json").write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    print(say("Updated deps.json to {requirement}. Reinstalling the venv.", requirement=requirement))
    return 0 if all(s.ok for s in setup.run(apply=True) if s.name == "venv") else 1


def main(argv: list[str]) -> int:
    if argv[:1] == ["try"] and len(argv) >= 2:
        return try_upgrade(argv[1], "--apply" in argv)
    if argv:
        print(__doc__, file=sys.stderr)
        return 2
    drift = False
    for name, pinned, have in status():
        mark = "OK " if have == pinned else "NG "
        drift |= have != pinned
        print(mark + " " + say("{name}: pinned {pinned} / installed {have}", name=name, pinned=pinned,
                               have=have or say("none")))
    return 1 if drift else 0
