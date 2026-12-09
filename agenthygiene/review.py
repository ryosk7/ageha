"""Monthly review: deterministic findings + an LLM-drafted proposal per stale memory. A human decides.

The reviewer agent is read-only by construction (no Edit/Write tools); it checks each memory against the
machine's current state and proposes keep / update / delete. The report is written to the state dir and
flagged as pending; the session-start notice shows it until `agent-hygiene ack`.
"""

from __future__ import annotations

import datetime as dt
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

STATE = Path(os.environ.get("AGENT_HYGIENE_STATE_DIR")
             or Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "agent-hygiene")
PENDING = STATE / "pending"
CLAUDE = os.environ.get("AGENT_HYGIENE_CLAUDE", "claude")
MODEL = os.environ.get("AGENT_HYGIENE_MODEL")
TIMEOUT_S = 1800

PROMPT = """あなたはエージェントのメモリと指示ファイルの見直し担当です。ファイルは編集せず、見直し案だけを日本語の Markdown で出力してください。

対象:
{targets}

機械的チェックの結果:
{findings}

期限（review_by）が近いメモリは、期限までに必要な作業（切り替え手順、更新手順）を具体的に示してください。外部チェックが FAILED なら、原因と直し方を示してください。

各メモリファイルについて、本文を読み、書かれた事実（パス、コマンド、設定値、サービスの状態、決定事項）を、このマシンの現在の状態と読み取り専用のコマンド（ls, cat, grep, systemctl --user status, which など）で照合してください。そのうえで、次のどれかを提案してください。
- **維持**：内容が今も正しい。最終確認日の更新だけでよい（`agent-hygiene touch <path>`）。
- **更新**：古い部分がある。置き換える文面をそのまま示す。
- **削除**：役目を終えた、または重複している。理由を示す。
- **判断が必要**：ユーザーの意思決定に依存する。何を確認すべきかを示す。

指示ファイルの古い参照や、読み込み量の予算超過・警告（WARN）があれば、修正案も示してください。WARN の場合は、hook や機械的チェックで強制済みの記述、一般論、重複を中心に、削れる箇所と削減バイト数の見積もりを示してください。根拠には、実行したコマンドと観察結果を必ず添えてください。推測だけで「正しい」と判断してはいけません。"""


@dataclass(frozen=True)
class CheckResult:
    command: str
    ok: bool
    output: str

    def __str__(self) -> str:
        return f"check `{self.command}`: {'OK' if self.ok else 'FAILED'} {self.output[-300:].strip()}"


def run_checks(commands: tuple[str, ...]) -> list[CheckResult]:
    """Configured drift checks (e.g. the Olares container copy). Run only in review: they may need the network."""
    out = []
    for c in commands:
        try:
            p = subprocess.run(c, shell=True, capture_output=True, text=True, timeout=120)
            out.append(CheckResult(c, p.returncode == 0, p.stdout + p.stderr))
        except subprocess.TimeoutExpired:
            out.append(CheckResult(c, False, "timed out after 120s"))
    return out


def write_report(targets: list[Path], findings: list[str], today: dt.date) -> Path:
    STATE.mkdir(parents=True, exist_ok=True)
    report = STATE / f"review-{today.isoformat()}.md"
    prompt = PROMPT.format(targets="\n".join(f"- {t}" for t in targets) or "- （なし）",
                           findings="\n".join(f"- {f}" for f in findings) or "- （なし）")
    cmd = [CLAUDE, "-p", "--output-format", "text", "--strict-mcp-config", "--tools", "Bash,Read,Grep,Glob",
           "--allowedTools", "Bash,Read,Grep,Glob", "--disallowedTools", "Edit,Write,MultiEdit,NotebookEdit"]
    if MODEL:
        cmd += ["--model", MODEL]
    p = subprocess.run(cmd, input=prompt, capture_output=True, text=True, cwd=STATE, timeout=TIMEOUT_S)
    if p.returncode != 0 or not p.stdout.strip():
        raise RuntimeError(f"review agent failed (exit {p.returncode}): {p.stderr.strip()[:500]}")
    header = (f"# エージェントのメモリ・指示ファイルの見直し案（{today.isoformat()}）\n\n"
              "この案は自動で作られました。採用するかはユーザーが決めます。確認が終わったら `agent-hygiene ack` を実行します。\n\n")
    report.write_text(header + p.stdout.strip() + "\n", encoding="utf-8")
    PENDING.write_text(str(report))
    return report


def pending_report() -> Path | None:
    if PENDING.is_file():
        p = Path(PENDING.read_text().strip())
        return p if p.is_file() else None
    return None


def ack() -> None:
    PENDING.unlink(missing_ok=True)
