"""Chief bot turns in the shared chat (roadmap chat/S3).

Loads chief from its bot folder (`agentkit.bots.load("chief")`), chooses its model through `agentkit.fit.chief`,
calls the runtime in strict read-only mode with an empty working directory, tracks per-turn provenance for safe
session resumption, and validates/saves drafted specs atomically with SHA-256 hashes recorded in the chat log.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

import yaml

from agentkit import bots, fit, registry, runtimes, settings, spec, text, tunables

from . import chatlog

REPLY_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["reply", "spec"],
    "properties": {
        "reply": {"type": "string"},
        "spec": {"type": ["string", "null"]},
    },
}

WITHHELD = "[withheld: cites a personal decision]"
PRIVATE_MESSAGE_ERROR = "private: this message cites a personal decision and chief's model is off this machine"
PRIVATE_INSTRUCTIONS_ERROR = "private: chief's instructions cite a personal decision and chief's model is off this machine"


class Unavailable(RuntimeError):
    """Chief cannot run (missing/broken bot folder, no qualifying model, or private instructions on egress)."""


class _PrivateError(RuntimeError):
    pass


class _UnsafeError(RuntimeError):
    pass


@dataclass(frozen=True)
class Chief:
    bot: bots.Bot
    model: registry.Model


def resolve() -> Chief:
    """Load chief's bot folder and select its model; raises Unavailable with the reason otherwise."""
    try:
        bot = bots.load("chief")
    except (bots.BotError, settings.SettingsError, OSError) as exc:
        raise Unavailable(str(exc)) from exc
    try:
        models = registry.load()
        roles = registry.roles()
        model = fit.chief(models, roles, bot.needs)
    except (fit.NoModel, SystemExit, OSError, ValueError) as exc:
        raise Unavailable(str(exc).removeprefix("ageha: ")) from exc
    if model.egress and spec.cites_personal(bot.instructions):
        raise Unavailable(PRIVATE_INSTRUCTIONS_ERROR)
    return Chief(bot=bot, model=model)


def context_messages() -> tuple[int, str | None]:
    """The configured context window size and an optional warning when falling back to the default."""
    default = tunables.value("chief_context_messages")
    try:
        raw = settings.get("chief_context_messages")
    except settings.SettingsError as exc:
        return default, f"chief_context_messages is not valid ({exc}); using {default}"
    try:
        n = settings.check("chief_context_messages", raw)
    except settings.SettingsError:
        return default, f"chief_context_messages is not valid ({raw!r}); using {default}"
    return int(n), None


def repo_toplevel(path: Path) -> Path | None:
    """Resolved git top-level directory for `path`, or None when `path` is outside a git repository."""
    try:
        p = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if p.returncode != 0 or not p.stdout.strip():
        return None
    return Path(p.stdout.strip()).resolve()


def validate_spec(spec_text: str) -> spec.Spec:
    """Validate a chief-drafted spec with `agentkit.spec.parse` and refuse any `acceptance:` front matter key."""
    parsed = spec.parse(spec_text)
    end = spec_text.find("\n---", 4)
    meta = yaml.safe_load(spec_text[4:end]) or {}
    if isinstance(meta, dict) and "acceptance" in meta:
        raise spec.SpecError("it has an acceptance key")
    return parsed


def atomic_write_bytes(path: Path, data: bytes, mode: int | None = None) -> None:
    """Write `data` to `path` via a temp file in the same directory and `os.replace`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _fingerprint_fields(model: registry.Model, cwd: Path, repo: Path | None) -> dict:
    cd = model.config_dir()
    return {
        "runtime": model.runtime,
        "endpoint": model.endpoint,
        "model_id": model.model_id,
        "egress": model.egress,
        "config_dir": str(cd) if cd is not None else None,
        "cwd": str(cwd),
        "repo": str(repo) if repo is not None else None,
    }


def _model_provenance(model: registry.Model, cwd: Path, repo: Path | None) -> dict:
    return {"model": model.name, **_fingerprint_fields(model, cwd, repo)}


def fingerprint(model: registry.Model, cwd: Path, repo: Path | None) -> str:
    """Hex SHA-256 fingerprint of a turn's runtime, endpoint, model_id, egress, config_dir, cwd and repo."""
    payload = json.dumps(_fingerprint_fields(model, cwd, repo), sort_keys=True).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _prepare_empty_cwd(state: Path) -> Path:
    """Create `<state>/chief-empty` (0o700) if missing and verify it is a real empty directory."""
    cwd_raw = state / "chief-empty"
    err = f"unsafe: {cwd_raw} is not an empty directory; chief does not run there until it is emptied"
    state.mkdir(parents=True, exist_ok=True)
    try:
        st = os.lstat(cwd_raw)
    except FileNotFoundError:
        try:
            os.mkdir(cwd_raw, 0o700)
        except FileExistsError:
            pass
        except OSError as exc:
            raise _UnsafeError(err) from exc
        try:
            st = os.lstat(cwd_raw)
        except OSError as exc:
            raise _UnsafeError(err) from exc
    except OSError as exc:
        raise _UnsafeError(err) from exc
    if not stat.S_ISDIR(st.st_mode):
        raise _UnsafeError(err)
    try:
        if os.listdir(cwd_raw):
            raise _UnsafeError(err)
    except OSError as exc:
        raise _UnsafeError(err) from exc
    return cwd_raw.resolve()


def _resume_session(
    view: chatlog.View,
    idx: int,
    stored: str | None,
    model: registry.Model,
    cwd: Path,
    repo: Path | None,
    fp: str,
) -> str | None:
    """Session id S to pass to `--resume`, or None. Egress models never resume; local models resume only when
    the chat log's `S@P` matches `fp`, the preceding message is that done turn's reply, and provenance matches."""
    if model.egress:
        return None
    if model.runtime not in runtimes.RESUMES or stored is None or "@" not in stored or idx <= 0:
        return None
    sess, _, stored_fp = stored.rpartition("@")
    if not sess or stored_fp != fp:
        return None
    prev_msg = view.messages[idx - 1]
    t = view.turns.get(prev_msg["id"])
    if t is None or t["bot"] != "chief" or t["state"] != chatlog.DONE:
        return None
    if t["session_id"] != stored:
        return None
    prov_path = chatlog.state_dir() / "chief-turns" / f"{t['id']}.json"
    try:
        prov = json.loads(prov_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(prov, dict):
        return None
    expected = _model_provenance(model, cwd, repo)
    if not all(prov.get(k) == v and type(prov.get(k)) is type(v) for k, v in expected.items()):
        return None
    return sess


def _format_message(msg: dict, *, redact_personal: bool) -> str:
    body = WITHHELD if (redact_personal and spec.cites_personal(msg["text"])) else msg["text"]
    return f"{msg['author']}: {body}"


def _system_text(bot: bots.Bot, add_dirs: tuple[Path, ...]) -> str:
    parts = [
        "You are chief, the person's chief of staff in ageha; when the person asks for a code change, "
        "put a complete ageha spec (front matter with title and allowed_paths, then Goal, What to build, "
        "Acceptance) in `spec` and say so in `reply`; otherwise `spec` is null; never put an `acceptance:` "
        "key in the front matter.",
    ]
    if add_dirs:
        parts.append(f"The repository you can read is at: {add_dirs[0]}")
    else:
        parts.append("No repository is readable in this turn.")
    if bot.tools == "none":
        parts.append("Do not use any tools in this turn.")
    return " ".join(parts)


def answer(log: chatlog.ChatLog, message_id: str, start_dir: Path) -> str | None:
    """Answer `message_id` as chief. Returns the turn id, or None when another window already claimed it."""
    turn_id = log.claim_turn("chief", message_id)
    if turn_id is None:
        return None
    ended = False
    try:
        resolved = resolve()
        bot, model = resolved.bot, resolved.model
        stored_sess = log.session_id("chief")
        view = log.view()
        idx = next((i for i, m in enumerate(view.messages) if m["id"] == message_id), None)
        if idx is None:
            raise RuntimeError(f"message {message_id!r} not found in chat log")
        target = view.messages[idx]
        if model.egress and spec.cites_personal(target["text"]):
            raise _PrivateError(PRIVATE_MESSAGE_ERROR)

        repo = repo_toplevel(Path(start_dir))
        state = chatlog.state_dir()
        cwd = _prepare_empty_cwd(state)
        add_dirs = (repo,) if (repo is not None and not model.egress) else ()
        fp = fingerprint(model, cwd, repo)

        resume_id = _resume_session(view, idx, stored_sess, model, cwd, repo, fp)
        if resume_id is not None:
            prompt = _format_message(target, redact_personal=False)
        else:
            n, _ = context_messages()
            lang = text.language()
            window = view.messages[max(0, idx + 1 - n) : idx + 1]
            conv = "\n".join(_format_message(m, redact_personal=model.egress) for m in window)
            prompt = f"{bot.instructions}\n\nPlease answer in {lang}.\n\nConversation:\n{conv}"

        call_s = fit.settings(model, "chief")
        req = runtimes.Request(
            prompt=prompt,
            cwd=cwd,
            log=state / "chief-logs" / f"{turn_id}.log",
            schema=REPLY_SCHEMA,
            access="read",
            system=_system_text(bot, add_dirs),
            add_dirs=add_dirs,
            resume=resume_id,
            thinking_budget=call_s.thinking_budget,
            timeout_s=call_s.timeout_s,
        )
        reply = runtimes.call(model, req)
        structured = reply.structured
        if not isinstance(structured, dict):
            raise ValueError("chief returned no structured reply")
        reply_text = structured.get("reply")
        spec_text = structured.get("spec")
        if not isinstance(reply_text, str) or not reply_text.strip():
            raise ValueError("chief returned an empty reply")
        if spec_text is not None and not isinstance(spec_text, str):
            raise ValueError("chief returned a non-string spec")

        spec_sha256: str | None = None
        if spec_text is not None and spec_text.strip():
            try:
                validate_spec(spec_text)
            except spec.SpecError as exc:
                reply_out = (
                    f"{reply_text.rstrip(chr(13) + chr(10))}\n"
                    f"The drafted spec is not valid and was not saved: {exc}. Ask chief to fix it."
                )
            else:
                spec_bytes = spec_text.encode("utf-8")
                spec_sha256 = hashlib.sha256(spec_bytes).hexdigest()
                atomic_write_bytes(state / "chief-specs" / f"{turn_id}.md", spec_bytes)
                drafted_line = f"Drafted in: {repo}" if repo is not None else "Drafted in: no git repository"
                saved_line = f"Spec saved: /run {turn_id} (sha256 {spec_sha256})"
                reply_out = f"{reply_text.rstrip(chr(13) + chr(10))}\n{drafted_line}\n{saved_line}"
        else:
            reply_out = reply_text

        prov = {**_model_provenance(model, cwd, repo), "spec_sha256": spec_sha256}
        atomic_write_bytes(
            state / "chief-turns" / f"{turn_id}.json",
            (json.dumps(prov, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8"),
        )
        session_stored = f"{reply.session_id}@{fp}" if (not model.egress and reply.session_id) else None
        log.end_turn(turn_id, chatlog.DONE, text=reply_out, session_id=session_stored)
        ended = True
        return turn_id
    except KeyboardInterrupt:
        if not ended:
            log.end_turn(turn_id, chatlog.CANCELLED)
        raise
    except (_PrivateError, _UnsafeError) as exc:
        if not ended:
            log.end_turn(turn_id, chatlog.FAILED, error=str(exc))
        return turn_id
    except Unavailable as exc:
        if not ended:
            log.end_turn(turn_id, chatlog.FAILED, error=f"unavailable: {exc}")
        return turn_id
    except runtimes.AgentError as exc:
        if not ended:
            log.end_turn(turn_id, chatlog.FAILED, error=f"{exc.kind}: {exc}")
        return turn_id
    except (Exception, SystemExit) as exc:
        detail = str(exc).strip() or type(exc).__name__
        if not ended:
            log.end_turn(turn_id, chatlog.FAILED, error=f"{type(exc).__name__}: {detail}")
        return turn_id
