---
name: agent-task
description: How the orchestrator (claude) delegates code changes in a git repository to Qwen through the agent-task pipeline - writing the spec (front matter title/allowed_paths), running it, and handling each exit code (merged, contract_rejected, escalated, needs_human, error). Use whenever code inside a git repository must change.
---

# agent-task による委任

実装は Qwen（claude-qwen）、レビューは前提を共有しない別の claude、merge の判定はスクリプトが行う（`~/.config/agents/agentkit/`）。git リポジトリ内のドキュメント以外のファイルは、Edit / Write で直接編集できない（hook `delegate_gate.py`）。シェルで回避しない。

## 手順

1. **調査と設計**：要件、既存コード、影響範囲を調べ、設計を決める。
2. **仕様書**：仕様書は契約にあたる。リポジトリ外（スクラッチパッドなど）に Markdown で書く。先頭の front matter は必須。
   ```
   ---
   title: 1行の要約（squash commit のタイトルになる）
   allowed_paths:      # 変更してよいファイルの glob。テストも含める。これ以外の変更は人間の判断に回る
     - src/foo/**
     - tests/test_foo.py
   ---
   ```
   本文には次を書く。Qwen は会話の文脈を持たず、文脈上限は約100kトークンなので、仕様書だけで作業できるよう自己完結させる。
   - 目的、変更箇所（パス、関数名）
   - 期待される動作、受け入れ条件（入力と期待出力、実行するコマンド）
   - 不変条件、異常系・境界条件
   - やってはならないこと
   大きな作業は、小さく独立したタスクに分ける。
3. **実行**：`agent-task run -C <repo> spec.md` を Bash の run_in_background で実行し、完了通知を待つ。結果は終了コードと最後の JSON で分かる。
   - `0` merged：完了。merge された内容を `git show` で確認してから報告する。
   - `5` contract_rejected：レビュアーが仕様の不備を指摘した。指摘に沿って仕様書を直し、再実行する。
   - `4` escalated：3往復しても承認されなかった。worktree と各回のログ（`agent-task status <id>`）を読み、原因を分析する。仕様の問題なら仕様を直した新しいタスクを流し、不要なら `agent-task discard <id>` を実行する。どちらでもなければユーザーに報告する。
   - `3` needs_human：検証とレビューは通ったが、merge の方針上（テストや verify・リント・CI 設定への変更、依存関係、マイグレーション、削除、範囲外の変更）人間の承認が必要。理由（human_reasons）と差分を要約してユーザーに伝える。
   - `1` error：ログを読み、原因をユーザーに報告する。
4. **承認はユーザーだけが行う**。`agent-task approve <id>` は対話端末でしか動かない。自分で実行しようとせず、方法を回避してもならない。ユーザーには、自分の端末（Rex のペインなど）で実行するよう伝える。
5. **報告**：skill `engineering-workflow` の「11. 実装結果の報告形式」で報告する。合わせて次を含める。
   - 誰が何をしたか（Qwen が実装、独立したレビュアーの判定、決定的チェックの結果）
   - merge されたかどうか
   - レビューで出た指摘
6. **再発防止**：`agent-task stats` で、繰り返し出るレビュー指摘を確認する。3回以上出た種類は、lint ルール、型、テストにできないかユーザーに提案する。採用するかはユーザーが決める。
