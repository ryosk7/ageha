"""Interface text: written in English in the code, shown in the user's language.

    say("No tasks are running.")
    say("Round {n}: {verdict}", n=2, verdict=v)

The first argument is always a literal English template (str.format; a literal brace is {{ or }}); values are
filled in after translation, so one translation serves every value. The language is AGEHA_LANG, else "language"
in ~/.config/ageha/models.local.json, else English.

Translations are made by a model (fit.translator) and kept per language in the state directory, so each template
is translated once and then shown the same way, fast, without a model. A template without a translation yet is
shown in English while a background `ageha translate` fills it in; `ageha translate` (also run by `ageha setup`)
translates every template in the code ahead of time. A translation is used only if it keeps exactly the
template's placeholders; otherwise the English stays. Nothing here blocks or fails on the model: the worst case
is English.

tests/test_text.py keeps Japanese out of code and the first argument of say() a literal (so it can be found).
"""

from __future__ import annotations

import ast
import json
import os
import string
import subprocess
import sys
import tempfile
from functools import cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE = "en"
CODE_DIRS = ("agentkit", "ageha", "agentoptimize", "agenttrace", "agenthygiene")
BATCH = 40


def state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state"
    return Path(os.environ.get("AGEHA_TEXT_DIR") or Path(base) / "ageha" / "text")


def language() -> str:
    if os.environ.get("AGEHA_LANG"):
        return os.environ["AGEHA_LANG"]
    from . import registry
    return registry.overlay().get("language") or SOURCE


def fields(template: str) -> list[str]:
    """The placeholders of a template, in order; ValueError when it is not a valid template."""
    return [f for _, f, _, _ in string.Formatter().parse(template) if f is not None]


def valid(template: str, translation: object) -> bool:
    if not isinstance(translation, str) or not translation.strip():
        return False
    try:
        return sorted(fields(translation)) == sorted(fields(template))
    except ValueError:
        return False


def _file(lang: str) -> Path:
    return state_dir() / f"{lang}.json"


@cache
def _table(lang: str) -> dict[str, str]:
    try:
        return json.loads(_file(lang).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def say(template: str, /, **values: object) -> str:
    lang = language()
    text = template
    if lang != SOURCE:
        found = _table(lang).get(template)
        if found is not None and valid(template, found):
            text = found
        else:
            _request(lang, template)
    return text.format(**values) if values else text


# ---------------------------------------------------------------- filling the table

_requested: set[str] = set()


def _request(lang: str, template: str) -> None:
    """Note a missing template and start one background translator (at most one per language)."""
    if os.environ.get("AGEHA_TRANSLATE") == "0" or template in _requested:
        return
    _requested.add(template)
    d = state_dir()
    try:
        d.mkdir(parents=True, exist_ok=True)
        with open(d / f"{lang}.pending", "a", encoding="utf-8") as f:
            f.write(json.dumps(template, ensure_ascii=False) + "\n")
        if _running(lang):
            return
        p = subprocess.Popen([sys.executable, "-m", "agentkit.text", lang, "--pending"], cwd=ROOT,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
        (d / f"{lang}.pid").write_text(str(p.pid))
    except OSError:
        pass  # translation is a nicety; the English is shown either way


def _running(lang: str) -> bool:
    from . import store
    try:
        return store.pid_alive(int((state_dir() / f"{lang}.pid").read_text()))
    except (OSError, ValueError):
        return False


def templates_in_code() -> list[str]:
    """Every literal first argument of say() in the code."""
    out: set[str] = set()
    for d in CODE_DIRS:
        for f in sorted((ROOT / d).rglob("*.py")):
            if f.name.startswith("test_"):
                continue
            for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == "say" \
                        and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                    out.add(node.args[0].value)
    return sorted(out)


def _ask_model(lang: str, batch: list[str]) -> dict:
    from . import fit, registry, runtimes
    model = fit.translator(registry.load())
    schema = {"type": "object", "properties": {"translations": {"type": "array", "items": {
        "type": "object", "properties": {"source": {"type": "string"}, "translation": {"type": "string"}},
        "required": ["source", "translation"]}}}, "required": ["translations"]}
    prompt = (f"Translate these interface strings of a developer tool (a coding-agent harness) from English into the "
              f"language with code {lang!r}. Keep every {{placeholder}} exactly as written, keep commands, paths, "
              "identifiers, `backticks` and product names unchanged, keep it short and natural for a terminal UI. "
              "Use the established terms of terminal software: a pane is a split region of a terminal window "
              "(transliterate the English word pane; do not confuse it with bread), a tab is a whole window. "
              "Return one entry per string with the exact source.\n\n" + json.dumps(batch, ensure_ascii=False, indent=0))
    with tempfile.TemporaryDirectory() as tmp:
        reply = runtimes.call(model, runtimes.Request(prompt=prompt, cwd=Path(tmp), log=Path(tmp) / "log",
                                                      schema=schema, timeout_s=600))
    return {e.get("source"): e.get("translation") for e in (reply.structured or {}).get("translations", [])}


def fill(lang: str, wanted: list[str], ask=_ask_model) -> int:
    """Translate the templates in `wanted` that have no valid translation yet; returns how many were added."""
    have = dict(_table(lang))
    todo = [t for t in dict.fromkeys(wanted) if not valid(t, have.get(t))]
    added = 0
    for i in range(0, len(todo), BATCH):
        batch = todo[i:i + BATCH]
        try:
            got = ask(lang, batch)
        except Exception as e:  # noqa: BLE001 - one failed batch leaves English for those strings, nothing else
            print(f"ageha translate: a batch failed: {e}", file=sys.stderr)
            continue
        fresh = {t: got[t] for t in batch if valid(t, got.get(t))}
        if fresh:
            current = {**dict(_table(lang)), **_reread(lang), **fresh}
            _write(lang, current)
            added += len(fresh)
    return added


def _reread(lang: str) -> dict:
    _table.cache_clear()
    return dict(_table(lang))


def _write(lang: str, table: dict) -> None:
    f = _file(lang)
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(table, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    tmp.replace(f)
    _table.cache_clear()


def main(argv: list[str]) -> int:
    lang = argv[0] if argv and not argv[0].startswith("-") else language()
    if lang == SOURCE:
        print("ageha translate: the language is English; nothing to translate.")
        return 0
    if "--pending" in argv:
        pending = state_dir() / f"{lang}.pending"
        wanted = []
        if pending.is_file():
            wanted = [json.loads(l) for l in pending.read_text(encoding="utf-8").splitlines() if l.strip()]
            pending.unlink()
    else:
        wanted = templates_in_code()
    added = fill(lang, wanted)
    print(f"ageha translate: {added} new translations ({lang}), {len(_table(lang))} in all.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
