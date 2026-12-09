---
name: agent-task
description: How the orchestrator (claude) delegates code changes in a git repository to the implementer model through the ageha pipeline (`ageha run`, formerly agent-task) - writing the spec (front matter title/allowed_paths, Goal, Input domain, Out of scope), running it, reading typed stops, and handling each exit code (merged, contract_rejected, escalated, needs_human, error). Use whenever code inside a git repository must change.
---

# ageha による委任

実装とレビューの担当は、モデルの特徴から `agentkit/fit.py` が決める（実装は安くてツールを扱えるモデル、レビューは前提を共有しない別系統の強いモデル、リスクが高い変更ではさらに別系統のモデルも）、
merge の判定はスクリプトが行う（`~/.config/agents/agentkit/`、設計は `docs/ARCHITECTURE.md`）。
git リポジトリ内のドキュメント以外のファイルは、Edit / Write で直接編集できない（hook `delegate_gate.py`）。シェルで回避しない。
`agent-task` は `ageha` の旧名で、同じように動く。

## 手順

1. **調査と設計**：要件、既存コード、影響範囲を調べ、設計を決める。
2. **方向の共有**：リポジトリ直下の `AGENT_BRIEF.md`（人が書く、80 行以内）が、実装者とレビュアー全員に毎回渡る。
   ないリポジトリでは、最初に作ることをユーザーに提案する。
3. **仕様書**：リポジトリ外（スクラッチパッドなど）に Markdown で書く。先頭の front matter は必須。
   ```
   ---
   title: 1行の要約（squash commit のタイトルになる）
   allowed_paths:      # 変更してよいファイルの glob。テストも含める。これ以外の変更は人間の判断に回る
     - src/foo/**
     - tests/test_foo.py
   ---
   ```
   本文には次を書く。実装担当は会話の文脈を持たないので、仕様書と brief だけで作業できるよう自己完結させる。
   - **Goal**：目的と、なぜ必要か
   - 変更箇所（パス、関数名）と期待される動作
   - **Input domain**：現実に来る入力の範囲。**Out of scope**：扱わない入力（巨大な値、特殊な型など）。
     レビュアーは範囲外の入力では「重大」にできない。書かないと、ありえない入力への指摘でラウンドを空費する。
   - 受け入れ条件（入力と期待出力、実行するコマンド）
   - 実装者に見せたくない最終確認は front matter の `acceptance:`（コマンドの一覧）に書く。実装者とレビュアーには渡らず、
     検証の後に実行され、失敗すると番号だけが伝わる（見える評価に合わせた過剰適合を防ぐ）。
   - やってはならないこと
   大きさの目安は 1〜3 ファイル、150〜300 行。超えるなら分割する。2回差し戻されたら、膨らませずに分割する。
4. **実行**：`ageha run -C <repo> spec.md` を Bash の run_in_background で実行し、完了通知を待つ。
   Rex の中で実行すると、タスクは専用のタブで動く（進み・エージェントの操作・作業ツリーのシェル・パイプラインのログ）。
   全体は「ageha」タブ（`ageha watch`）、1 タスクは `ageha watch ID`。呼んだ側が終わってもタスクは Rex の中で続く。
   結果は終了コードと最後の JSON（`status`、`stop_reason`、`final_patch`）で分かる。`ageha status <id>` は次の手も示す。
   - `0` merged：完了。merge された内容を `git show` で確認してから報告する（GitHub の場合は手元も自動で fast-forward される）。
   - `5` contract_rejected：受け入れ条件を名指しした欠陥だけが差し戻しになる。指摘に沿って仕様を直し、再実行する。
     一度通った仕様は記録され、同じ内容なら再レビューされない。
   - `4` escalated：`stop_reason` を見る。`not_fixed`（前の指摘が一つも直らない）は仕様の分割か入力の範囲の追記、
     `max_rounds` は残った指摘の分析。作業は worktree と `final.patch` に残っている。続けるなら
     `ageha resume <id> [--spec 直した仕様]`（前の作業と残った指摘を引き継ぐ）、不要なら `ageha discard <id>`。
     レビューが厳しすぎると判断したら、ユーザーに `ageha approve`（残った指摘を表示して確認する）を案内する。
   - `3` needs_human：検証とレビューは通ったが、merge の方針上（テストや verify・リント・CI 設定への変更、依存関係、
     マイグレーション、削除、範囲外の変更）人間の承認が必要。理由と差分を要約してユーザーに伝える。
   - `1` error：`stop_reason` が `timeout`・`output_cap` ならタスクを小さく分ける。`interrupted` は中断（作業は保存済み）。
     それ以外はログを読み、原因をユーザーに報告する。
5. **承認はユーザーだけが行う**。`ageha approve` は人が対話端末で実行するもので、エージェントからは動かない。
   自分で実行しようとせず、回避もしない。ユーザーには、自分の端末（Rex のペインなど）で `ageha approve` を実行すると、
   日本語の要約が出て y / N / q で答えられることを伝える。
6. **報告**：skill `engineering-workflow` の「11. 実装結果の報告形式」で報告する。合わせて次を含める。
   - 誰が何をしたか（どのモデルが実装したか、独立したレビュアーの判定、決定的チェックの結果）
   - merge されたかどうか、止まったならその種類
   - レビューで出た指摘
7. **その他の道具**：同じ小さな仕様を 2 回並行で実装して良い方を残すなら `ageha compete spec.md`（選ぶのは記録された
   根拠で、LLM ではない）。設計の判断で意見が欲しいときは `ageha council "質問" --context ファイル`（会社の違うエージェントが
   独立に答え、根拠で集約する。egress のあるモデルには秘密を含めない。手元から出さないなら `--private`）。
8. **再発防止**：`ageha stats` で繰り返し出るレビュー指摘を、`ageha optimize run` で週次の指標を確認する。
   3回以上出た種類は、lint ルール、型、テストにできないかユーザーに提案する。採用するかはユーザーが決める。
   直した失敗は `evals/cases` に事例として加える（`ageha eval` が `make verify` で毎回再生する）。
