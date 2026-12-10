# ageha アーキテクチャ v5

2026-12-09 時点。v2（ベストプラクティス調査）を土台に、同日の実測した失敗から直し（v3）、設計の目標まで実装し（v4）、モデルを特徴で扱う形に作り替えたもの（v5）。
エージェント向けの短い要約は `AGENT_BRIEF.md`（実装者とレビュアーの全員に毎回渡される）。

## 目的
個人の開発機で、特徴の異なる複数のモデルを、それぞれが最も力を出せる役割で組み合わせて、
**人が承認するだけで、正しく検証された小さな変更が継続的に入る**状態を作る。
量ではなく、検証できる品質と、失敗から仕組みが良くなることを優先する。

## 役割
| 誰 | 役割 |
|---|---|
| ユーザー | 方向を決める。判定の仕組みに触る変更を承認する（承認できるのはユーザーだけ） |
| Claude（orchestrator） | 調査、設計、仕様、タスクの分割。結果を読んで次の手を決める |
| 実装担当のモデル | 1タスクを実装する。誰が担うかは特徴から決まる（下の「モデルと特徴」） |
| レビュー担当のモデル（リスクが高いときは別の系統のモデルも） | 仕様に照らして差分を検証する |
| 実行による関門（`make verify`） | 合否の主な根拠 |

## 流れ（1タスク）
```
仕様 ─► 仕様のレビュー（一度通った仕様は再レビューしない）
     ─► 実装 ─► 検証（make verify）─► レビュー ─► 判断の関数 ─┬► merge（自動、または承認待ち）
                     ▲                                               ├► 次のラウンド
                     └──────────── 指摘を渡す ◄──────────────────────┴► 打ち切り（理由の種類つき）
```
すべての出来事は、追記専用の出来事ログ（SQLite）に記録する。状態と次の手は、ログから導く。

## 原則
1. **合否の根拠は実行結果**。LLM のレビューは補助。レビュアーの意見が揃ったことは合格の理由にならない。
2. **方向を共有する**。実装者とレビュアーには、仕様だけでなく、プロジェクトの短い要約（`AGENT_BRIEF.md`）を毎回渡す。
   仕様には「なぜ（Goal）」と「入力の範囲（Input domain）」と「範囲外（Out of scope）」を書く。
3. **重大な指摘には、現実の失敗が要る**。「重大」は、仕様の入力の範囲で実際に起きる失敗と、その再現方法を示せた指摘だけ。
   それ以外（ありえない入力、好み、仕様にない要求）は「軽微」として記録する（2026-12-09、巨大な整数や特殊な型への
   指摘で3ラウンドが空回りし、コードが不要に重くなった）。
4. **仕様のレビューは安定させる**。差し戻せるのは、受け入れ条件を名指しできる欠陥（確かめられない、矛盾、目的に必要な要件の
   欠落、危険）だけ。ほかは助言。一度通った仕様は、ハッシュで記録して再レビューしない（同じ仕様が通ったり 10 件で差し戻されたり
   した）。
5. **タスクは小さく**。目安は 1〜3 ファイル、150〜300 行、20 分以内。実装担当の得意な大きさ（`good_diff_lines`）を超えない（約 700 行のタスクは指摘が減らずに打ち切られた）。
6. **作業は捨てない**。どんな止まり方でも、差分を保存し、止まった理由を種類つきで記録する。「実行中」のまま放置しない。
7. **直っていく限り続け、直らないときだけ早く止める**。2ラウンド目以降のレビューは、前のラウンドの重大な指摘それぞれが直ったかを
   判定する（`previous`）。一つでも直っていれば、新しい指摘が出ても次のラウンドへ進む。一つも直っていなければ止める（`not_fixed`）。
   件数だけで判断すると、直したうえで新しい指摘が見つかった前進まで止めてしまった（2026-12-09）。
8. **モデルの弱点は特徴として書き、方針が補う**。たとえば「思考が止まらない」（`thinking_runaway`）モデルには思考量の上限を
   かける（上限なしでは 16k トークンを思考に使い切って何も書けなかった）。名前で分岐するコードは書かない。
9. **部品には存在理由を書く**。どのモデルの、どの弱点を補うかを書き、モデルが変わったら外せるか確かめる。
10. **人が判断するのは、判定を作るものの変更だけ**。merge の方針とその入力（`policy.py`、`verify.py`、`spec.py`、`task.py`、
   `reviewers.py`、`fit.py`、`models.json`、`agentkit.json`）、検証の入口（`Makefile`、`evals/**`）、関門の hook、回帰テストが
   使う偽のエージェント、ユーザーの指示。それ以外は検証と独立したレビューを通れば自動で merge する。既存のテストは、期待値が
   仕様に合わせて変わってよい。テストケースやアサーションが減る、常に真になる、import が差し替わる、skip が足されるときだけ
   人が見る（行が変わったことだけで止めると、表示を変える仕様で毎回人が呼ばれた。2026-12-09、PR #2）。方針が変わったら
   `ageha recheck` が承認待ちのタスクを今の方針で判定し直す（人の承認の代わりにはならない）。merge の直前に main が進んで
   rebase が衝突したら、作業を新しい main に載せ、衝突の印を残したまま実装担当に解かせる（続けて衝突したときだけ人が見る）。

## 部品
| 部品 | 場所 | 補う弱点 |
|---|---|---|
| 仕様の解析 | `agentkit/spec.py` | 曖昧な依頼 |
| 仕様のレビューと記録 | `agentkit/agents.py`, `agentkit/pins.py` | 実装前の欠陥、レビューの判定のばらつき |
| 実装と検証のループ | `agentkit/task.py` | 一発では正しく書けない |
| 判断の関数 | `agentkit/decide.py` | 空回り、同じ指摘の繰り返し |
| 出来事ログ | `agentkit/events.py` | 状態の食い違い、途中で止まった記録の欠落 |
| 止まり方の記録と差分の保存 | `agentkit/task.py`, `agentkit/store.py` | 作業の喪失 |
| merge の方針 | `agentkit/policy.py`, `.agent-policy.json` | 判定の仕組みへの自己改変 |
| 他社のレビュアー | `agentkit/reviewers.py` | 同じモデルの系統的な見落とし |
| `ageha` コマンド | `ageha/` | 操作が多くて分かりにくい |
| 進捗の表示 | `ageha watch`、`ageha/board.py`（出来事から段階を組む純粋な関数）、`ageha/tui.py`（rich） | 何が起きているか見えない |
| 利用者に見せる文言 | `agentkit/text.py`（`say()` は英語のテンプレートに値を入れるだけ） | 画面は英語だけ（2026-12-10 に決定）。実行時にモデルが訳して手元に保存する方式は、訳がレビューもテストも通らずマシンごとにずれた（pane が「パン」になった）のでやめた。利用者の言語（`language` 設定）は、エージェントが利用者に向けて書く報告や回答のプロンプトにだけ使う。`tests/test_text.py` がコードに日本語がないことを検査する |
| 利用者の設定とオンボーディング | `agentkit/settings.py`、`ageha/onboarding.py`、`ageha config` | 言語、commit の作成者、追加の trailer、merge の既定、通知先を毎回どこかに書き散らす。初めて端末で `ageha` を使ったときに一度だけ聞き、`ageha config` で直す。プロジェクトごとの上書きは手元（`~/.config/ageha/projects/`）にだけ置き、リポジトリには入れない。判定に関わる設定（agentkit.json、policy）はここでは変えられない |
| 実装担当の閉じ込め | `agentkit/runtimes.py`（`sandbox_settings`） | 仕様やコードに紛れた指示で、鍵を読む・外へ送る。コマンドは OS の sandbox（bubblewrap）で通信なし・書き込みは作業ツリーだけ・$HOME は読めない。Read/Edit は作業ディレクトリの外を読めない。sandbox が使えなければ実行しない |
| テストの効き目 | `agentkit/verify.py`（`test_strength`） | 足したテストが何も確かめていない。変更のテストを元のコードに載せて検証し、通ってしまうならレビュアーに事実として渡す |
| トークンの上限 | `agentkit.json` の `task_token_budget`、`agentkit/config.py` | 暴走したタスクが際限なく使う。超えたら `budget` で止める（作業は保存） |
| 人への通知 | `agentkit/notify.py` | 判断待ちに誰も気づかない。タブの端末への通知と、手元の設定の `notify_command`（スマホなど） |
| Rex のタスクごとのタブ | `agentkit/rexui.py` | 進みを見に行く手間、終わったタブが残る、呼んだ側のセッションが終わるとタスクも止まる |
| 実装担当の対話ペイン | `agentkit/panes.py`、`agentkit/pane_exec.py` | 実装中に考えていることが見えない、途中で指示を出せない。Rex の中では実装担当を対話型の Claude Code としてタスクのタブのペインで動かす。最初のメッセージが指示、Stop hook の記録で完了を知り、pid で終える。権限はヘッドレスと同じで、許可外は聞かずに断る（`dontAsk`）。設定が作業ツリーを信頼していないとき（`ageha setup` が信頼を付ける）、Rex の外、指示が長すぎるときはヘッドレスに戻る |
| 動いているエージェントの一覧 | `ageha watch`（`ageha/fleet.py` がデータとキー、`ageha/tui.py` が描画） | どのエージェントが何をしているか見えない、見に行く・指示する手間。タスクと Claude Code のサブエージェントを並べ、Enter で行動と思考の小窓、`t` タブ、`p` ペイン、`i` で実装担当のペインへ一行送る。サブエージェントは親セッションの中で動くので、見るだけ |
| 作業ツリーの置き場所 | `agentkit/worktrees.py`（bare リポジトリでは workmux） | 作業ツリーが見えない場所に散る |
| トレースの週次レポート | `agentoptimize/` | 無駄が見えない |
| 観測 | Langfuse（`agenttrace/`） | 判断には使わない、観測だけ |
| 隠した受け入れ検査 | 仕様の `acceptance`（`agentkit/verify.py`） | 見える評価に合わせた過剰適合 |
| 途中からの再開 | `ageha resume`（`agentkit/task.py`） | 止まった作業のやり直し |
| 編集ごとの点検 | `hooks/edit_check.py`（実装できるモデルの設定の PostToolUse） | 構文の誤りに何ターンも後で気づく |
| ハーネスの回帰テスト | `evals/cases`, `ageha eval`（`make verify` に含む） | 直した失敗の再発、最適化による自己採点 |
| 合議 | `ageha council`（LangGraph、SQLite で再開可能） | 一つのモデルの思い込み |
| 競争実装 | `ageha compete` | 一回の実装のばらつき |
| モデルの特徴 | `models.json`, `~/.config/ageha/models.local.json`, `agentkit/registry.py` | モデルへの依存がコードに散る |
| 特徴から振る舞いを導く方針 | `agentkit/fit.py`（純粋な関数） | 役割と設定の決め打ち |
| 接続のアダプター | `agentkit/runtimes.py`, `adapters/anthropic_proxy.py`, `bin/ageha-agent` | CLI ごとの違いが全体に漏れる |
| 環境の再現と依存の固定 | `ageha setup`, `ageha deps`, `deps.json` | 手作業の設定、確かめていない更新 |
| 改善の提案 | `ageha optimize propose` | 計測が改善につながらない |

## モデルと特徴
モデルはどこで動いていても同じものとして扱う。違いは特徴だけで、ハーネスは特徴から振る舞いを決める。
- **特徴（`models.json`）**：推論の強さ（reasoning）、的外れな差し戻しの少なさ（calibration）、構造化出力の信頼性
  （structured）、ツール操作の上手さ（tool_use）、出力の上限、確実に仕上げられる差分の大きさ（good_diff_lines）、
  同時に処理できる数（concurrency）、費用（cost）、思考が止まらない癖（thinking_runaway）、系統（family）。
  値は観測や実測に基づき、その根拠を `observed` に書く。
- **接続**：実行方式（claude-code、codex-cli、agy-cli）、コマンド、モデル ID、Anthropic 互換のサーバー（endpoint）。
  マシン固有の値（アドレス、サーバーが出すモデル ID、設定ディレクトリ、別名、データが外に出るか＝egress）は
  `~/.config/ageha/models.local.json` に書き、公開リポジトリには入れない。
- **方針（`agentkit/fit.py`）**：実装は、ツールを扱える中で最も安いモデル。仕様とコードのレビューは、推論が強く
  calibration の高いモデルで、実装担当と違う系統を優先する（同じ系統は盲点が重なる）。リスクが高い変更では、まだいない
  系統から一つずつ追加のレビュアーを選ぶ。合議は系統ごとに最良の一つ。呼び出しの設定（思考量の上限、差分の上限、
  並列数）も特徴から決める。
- **秘密**：egress のあるモデルには、送ってよいものだけを送る（`ageha council --private` は手元から出ないモデルだけ）。
- **pass^k**：`ageha eval --real` は、既定の probe（`evals/probe/spec.md`）を新しい小さなリポジトリで k 回実行し、全部 merge できたか
  と、そのときの配役を `~/.local/state/ageha/pass-k.jsonl` に記録する。定期実行は上書きファイルに
  `"pass_k": {"on_calendar": "Sun 03:00", "k": 3}` を書いたときだけ `ageha setup` が systemd のタイマーを入れる（本物の
  モデルを呼ぶので opt-in）。
- **記録からの見直し**：`ageha models observe` がタスクの記録からモデルごとの実績（重大な指摘のうち根拠不足だった割合、使えな
  かったレビュー、止まり方、収束した/しなかった差分の大きさ）を集め、`models.json` の見直し案を根拠つきで出す。書き換えは
  しない。`models.json` は配役を決めるので、変更には人の承認が要る（merge の方針の判定対象）。
- コードにモデル名を書かないことは `tests/test_no_model_names.py` が検査する。新しいモデルは `models.json` に特徴を
  書くだけで使えるようにする。

## 出来事ログ
`~/.local/state/agent-task/events.db`、テーブル `events(task_id, seq, ts, type, payload)`。追記のみ。
種類：`task_started`, `contract_reviewed`, `contract_pinned`, `implemented`, `verified`, `reviewed`, `decided`,
`stopped`, `merged`, `needs_human`, `approved`, `discarded`, `synced`, `imported`。`task.json` は表示用の写しで、正はログ。

## 止まり方の種類
`contract_rejected`（仕様を直す）、`not_fixed`（前の指摘が一つも直らない）、`no_progress`（判定がないときの予備：指摘が減らない）、
`oscillation`（同じ指摘の繰り返し）、`held`（`ageha compete` の候補として保留）、
`max_rounds`、`timeout`（エージェントの時間切れ）、`output_cap`（出力の上限）、`agent_error`、`interrupted`（シグナル）、
`stale`（プロセスが消えた）、`gate_failure`（rebase 衝突など）。
どれも差分を `tasks/<id>/final.patch` に保存し、worktree とブランチを残す。止まったタスクは `ageha resume` で続けるか、
`ageha approve`（残った指摘を表示して確認する）で人が引き取る。

## やらないこと
- 複数ラウンドの議論、レビュアーの合意だけでの合格、外部の根拠なしの自己修正。
- 指摘のたびに膨らむ仕様（2回差し戻されたら分割する）。
- LLM に書かせた長い文脈ファイル（`AGENT_BRIEF.md` は人が書き、80 行以内に保つ）。

## 合議と改善の流れ
- 合議：同じ質問を、会社の違うエージェントにそれぞれ独立に答えさせ（互いの答えは見せない）、判定役が匿名・順不同で読み、
  根拠のある主張を重く見て結論、全員が支持した点、意見が分かれた点とその決め手をまとめる。多数決や複数ラウンドの議論はしない。
- 改善：`ageha optimize run`（週次の計測）→ `propose`（根拠つきの提案を仕様として書くだけ）→ 人が選んで `ageha run`。
  検証に回帰テストが含まれ、`evals/**` と判定の仕組みは人の承認なしに変えられないので、最適化は自分の採点を変えられない。

## これから
| 段階 | 内容 |
|---|---|
| 済 | 思考の上限、仕様レビューの判定の絞り込み、方向の共有、レビューの基準、仕様の記録、捨てない、出来事ログと判断の関数、`ageha` コマンド（承認、進捗、merge 後の同期、再開）、隠した受け入れ検査、指摘ごとの収束判定、編集ごとの点検、回帰テスト集、合議、競争実装、エージェントの登録、`ageha setup` / `deps`、改善の提案 |
| 済（v5） | モデルを特徴で扱う（`models.json`、`fit`、接続のアダプター）、`ageha models observe`（見直し案は月次の hygiene レポートに載る）、pass^k の定期計測の仕組み（`ageha eval --real` の既定の probe と履歴、上書きファイルの `pass_k` で有効にするタイマー） |
| 済（2026-12-09） | bare リポジトリへの移行（`~/dev/ageha/.bare`、worktree は `main` と `foundation`、`~/.config/agents` は `main` への symlink） |
| 済（2026-12-09） | pass^k の定期計測（毎週日曜 03:00、k=3） |
| 済（2026-12-09） | 見せ方と作業場所：rich の画面（`ageha watch` は全体、`ageha watch ID` はタスクの段階ごとの進み、`--feed` はエージェントの操作）、Rex のタスクごとのタブ（進み・操作・作業ツリーのシェル、結果をタブ名に出し、merge したら閉じる）、bare リポジトリでは workmux が作業ツリーを作る（`~/dev/<repo>/<タスク>`、`workmux list` に出る） |
| 済（2026-12-09） | タスクを Rex の中で動かす：Rex の中では `ageha run` がパイプラインそのものを新しいタブで動かし、`rex wait` で待って結果を受け取る。タスクはタブの中で見え、タブを閉じれば止まり（作業は保存）、呼んだ側（エージェントのセッション）が終わっても続く。呼んだ側がいなくなった merge 済みのタスクは自分のタブを閉じる |
| 済（2026-12-10） | 実装担当を対話ペインで動かし、`ageha watch` を選んで見て・飛んで・指示できる一覧にした（サブエージェントも載る） |
| 済（2026-12-10） | 他のハーネスの調査（Claude・Codex・Gemini の独立調査）から、実装担当の閉じ込め、テストの効き目の測定、タスクごとのトークン上限、判断待ちの通知 |
| 次 | 定期計測と `ageha models observe` の結果を見て、models.json の値を実測で直していく |

### bare リポジトリへの移行の手順
実行中のタスク（`ageha status` で running）がないときに行う。hook と launcher は `~/.config/agents` を指しているので、そのパスは
symlink として残す。
1. `git clone --bare ~/.config/agents ~/dev/ageha/.bare`、`echo 'gitdir: ./.bare' > ~/dev/ageha/.git`、
   `git -C ~/dev/ageha config remote.origin.url https://github.com/ryosk7/ageha.git`、
   `git -C ~/dev/ageha config remote.origin.fetch '+refs/heads/*:refs/remotes/origin/*'`
2. `git -C ~/dev/ageha worktree add main main`、foundation などの作業用ブランチも同じように worktree にする
3. `mv ~/.config/agents ~/.config/agents.old && ln -s ~/dev/ageha/main ~/.config/agents`
4. 機械ローカルで追跡していないファイル（`langfuse.env` など）を `agents.old` から移す。`ageha setup --check` が全部 OK で、
   `make verify` が通ることを確かめる
5. 古いタスクの worktree は `agents.old` の `.git` を指しているので、`ageha discard` で片付けてから `agents.old` を消す
