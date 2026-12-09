"""Point every agent's native tracing at Langfuse, from ~/.config/agents/langfuse.env (the single source of keys).

- claude and every other Claude Code agent in agents.json (e.g. the local one): Claude Code OTel traces (beta) via "env" in settings.json. Spans per turn
  (claude_code.interaction), per API request (claude_code.llm_request: model, tokens, ttft) and per tool call.
  Prompt and tool content are included (OTEL_LOG_*): the data stays on the Olares box.
  OTel metrics/logs exporters stay "none" (Langfuse ingests traces only).
- codex: off (CODEX_TRACING); the managed [otel] block in ~/.codex/config.toml keeps metrics off.
- agentkit: reads langfuse.env itself (agentkit/tracing.py); nothing to write.
- agy: no native exporter; not covered.
Idempotent; `--off` removes everything it added. Files that receive the auth header are kept mode 600.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
from pathlib import Path

from .otlp import Config

HOME = Path(os.environ.get("AGENTTRACE_HOME", Path.home()))


def claude_settings() -> list[Path]:
    """settings.json of the orchestrator's Claude Code and of every claude-code agent with its own config dir."""
    from agentkit import registry
    paths = [HOME / ".claude/settings.json"]
    for agent in registry.load().values():
        if agent.runtime == "claude-code" and agent.config_dir_env:
            d = agent.config_dir()
            if d and d / "settings.json" not in paths:
                paths.append(d / "settings.json")
    return paths


CODEX_CONFIG = HOME / ".codex/config.toml"
BEGIN, END = "# >>> agenttrace (managed by agent-trace setup) >>>", "# <<< agenttrace <<<"


def claude_env(cfg: Config) -> dict[str, str]:
    return {
        "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
        "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA": "1",
        "OTEL_TRACES_EXPORTER": "otlp",
        "OTEL_METRICS_EXPORTER": "none",
        "OTEL_LOGS_EXPORTER": "none",
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "http/json",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": cfg.traces_endpoint,
        "OTEL_EXPORTER_OTLP_TRACES_HEADERS": f"Authorization={cfg.auth_header},x-langfuse-ingestion-version=4",
        "OTEL_TRACES_EXPORT_INTERVAL": "1000",
        "OTEL_LOG_USER_PROMPTS": "1",
        "OTEL_LOG_TOOL_DETAILS": "1",
        "OTEL_LOG_ASSISTANT_RESPONSES": "1",
    }


MANAGED_KEYS = tuple(claude_env(Config("http://x", "p", "s")))


def _backup(p: Path) -> None:
    shutil.copy2(p, p.with_name(f"{p.name}.bak-agenttrace-{time.strftime('%Y%m%d%H%M%S')}"))


def _write_private(p: Path, text: str) -> None:
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(text)
    tmp.chmod(0o600)
    tmp.replace(p)


def apply_claude(p: Path, cfg: Config | None) -> str:
    if not p.is_file():
        return f"skip {p} (missing)"
    d = json.loads(p.read_text())
    env = d.setdefault("env", {})
    before = dict(env)
    for k in MANAGED_KEYS:
        env.pop(k, None)
    if cfg is not None:
        env.update(claude_env(cfg))
    if env == before:
        return f"unchanged {p}"
    _backup(p)
    _write_private(p, json.dumps(d, indent=2, ensure_ascii=False) + "\n")
    return f"updated {p}"


def codex_block(cfg: Config | None) -> str:
    """The whole [otel] table lives in the managed block, so it is never declared twice."""
    if cfg is None:
        return f'{BEGIN}\n[otel]\nmetrics_exporter = "none"\n{END}\n'
    return (f'{BEGIN}\n[otel]\nmetrics_exporter = "none"\nlog_user_prompt = true\n\n'
            f'[otel.trace_exporter."otlp-http"]\nendpoint = "{cfg.traces_endpoint}"\nprotocol = "json"\n\n'
            f'[otel.trace_exporter."otlp-http".headers]\n"Authorization" = "{cfg.auth_header}"\n'
            f'"x-langfuse-ingestion-version" = "4"\n{END}\n')


def apply_codex(p: Path, cfg: Config | None) -> str:
    if not p.is_file():
        return f"skip {p} (missing)"
    text = p.read_text()
    stripped = re.sub(rf"\n?{re.escape(BEGIN)}.*?{re.escape(END)}\n?", "\n", text, flags=re.S)
    stripped = re.sub(r'^\[otel\]\nmetrics_exporter = "none"\n', "", stripped, flags=re.M)  # pre-agenttrace table
    if re.search(r"^\[otel[.\]]", stripped, re.M):
        raise SystemExit(f"{p} has its own [otel] settings; merge them by hand, then re-run")
    new = stripped.rstrip("\n") + "\n\n" + codex_block(cfg)
    if new == text:
        return f"unchanged {p}"
    _backup(p)
    _write_private(p, new)
    return f"updated {p}"


CODEX_TRACING = False  # 2026-12-09: ~2,900 internal spans (receiving, handle_responses, fs.*) per review and no
# token usage; 98% of a task trace was Codex noise. agentkit's own span already times the Codex reviewer.


def apply(cfg: Config | None) -> list[str]:
    return [apply_claude(p, cfg) for p in claude_settings()] + [apply_codex(CODEX_CONFIG, cfg if CODEX_TRACING else None)]
