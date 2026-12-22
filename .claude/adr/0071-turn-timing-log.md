# ADR-0071: ターンごとの区間計測ログ（[TURN_TIMING]）

## Status: accepted

## Context:
#151。本番の計測では、メッセージ到着から最初のログ行まで p50 1.49s、到着から最初のモデル token まで p50 10.5s かかっている。回答本文が見え始めるのは、本文の生成開始から p50 1.2s / p90 6.8s 遅れる。

- 既存のログは区間ごとにばらばら。`claude_api_slow_first_byte` は閾値を超えたときだけ出る。`ttft_ms` は API 呼び出し単位で、ターン全体の中での位置が分からない。FIFO 待ち、journal の stage、recall、MCP 選択、最初の draft 投稿のどこで時間を使っているかを、1ターン単位で並べて見る手段が無かった。
- 以降の最適化 PR（受付の背景化、prewarm、stream 描画の分離）は、効果をこのログで確かめる前提で作る。

## Decision:
- 新モジュール `services/turn_timing.py`。可変の `TurnTiming` を ContextVar に置く。task と `asyncio.to_thread` は context をコピーするので、同じオブジェクトを共有し、子 task の mark も同じターンに入る。
- 基準時刻はメッセージの到着時刻。Discord の snowflake から `((id >> 22) + 1420070400000) / 1000` で求める。各 mark は、この基準からのミリ秒で出す。壁時計を使うのは `entry`（到着 → `begin()`）だけ。それ以降の mark は `begin()` で取った `time.monotonic()` からの差を `entry` に足して出す。ターン中に NTP で時計が飛んでも区間は狂わない。
- `mark(name)` は first-write-wins。timing が無いとき（テスト、bot 外の呼び出し）は ContextVar を1回読むだけの no-op にする。`emit()` は1回だけ INFO 行を出し、その後の mark は無視する。ターンより長生きする task が後から書き込んでも行は変わらない。
- `on_message` の `_conversation_scoped` ラッパーで `begin()` し、その finally で `finish(require="admitted")` する。ラッパーは on_message 全体を包むので、待機中キャンセルなどの早期 return も含めて、受理されたターンは必ず1行になる。bot 宛てでないメッセージ（admission で None）は出さない。
- 出す項目（ラベル = 置き場所）:
  - `entry` = on_message の入口（到着 → handler の遅れ）
  - `admitted` / `fifo_acquired` / `staged` = `bot.py`
  - `recall_start` / `recall_end` = `bot_pipeline/context.py`。recall_end は mem0 task の done-callback で付ける
  - `prep_start` = `call_with_tools` が semaphore を取った直後
  - `prep_end` / `api_calls` = Messages API への POST（共有 OAuth httpx client の request hook）。最初の POST で prep_end、POST ごとに api_calls を1増やす
  - `first_byte` = 最初の Messages API 応答のヘッダ受信（同 client の response hook）。SDK はこの直後に `message_start` を返す
  - `first_thinking_delta` / `first_text_delta` = renderer の計画 preview / 本文 preview に最初の delta が届いた時刻。callback が配線されていないターン（熟考の本文、privacy guard 中）には付かない
  - `first_draft_sent` と `first_draft_rest_ms` = 最初の回答メッセージの投稿完了と、その REST 呼び出しにかかった時間
  - `end` = on_message 終了時（後片付けを含む）
  - `api_calls` = そのターンの Messages API 呼び出し回数
- 行に載せるのは rid（相関用の乱数 id）と、時間・回数だけ。message / channel / user の id と本文は載せない。
- `TURN_TIMING_LOG_ENABLED`（既定 `"1"`）を `begin()` の時点で読む。`"0"` ならオブジェクトを作らず、ログも出さない。

## Consequences:
- `services/claude_api/tool_loop.py` は release gate が sha256 で固定している（`docs/2026-07-14-refactor-protected-manifest.sha256`、`scripts/check_release_gate.py` の `TOOL_LOOP_PROTECTED_PATHS`）。1行でも変えると deploy が止まるので、tool_loop には手を入れていない。そのため API 区間は httpx の event hook で取り、`ttft_ms` と同じ「最初の SSE event」ではなく「最初の応答ヘッダ」になる。共有 OAuth client を使うのは `call_with_tools`（compaction・verifier を含む）だけなので、recall の Haiku 呼び出しは数えない。
- 受理されたターンごとに1行増える（1日約30ターンなら無視できる量）。`[HTTP_CALLS]` と同じ rid で突き合わせられる。
- 基準時刻は Discord 側の時計なので、ホストの時計とのずれがそのまま `entry` に乗る。区間の差（`first_draft_sent - first_text_delta` など）は monotonic なので、ずれも時計の飛びも乗らない。
- httpx の hook は例外を外に出さない（`url` / `method` の無い request、request の無い response でも黙って何もしない）。共有 client のすべての API 呼び出しの中で走るため。
- 指定では recall_end を `bot_preprocess.py` に1行足す案だったが、その行には import の追加も要る。`bot_preprocess.py` の import 部分は別の PR が編集中なので、同じ task に `bot_pipeline/context.py` で callback を付けた。`launch_context_tasks` は同期関数なので、callback を付ける前に task が終わることは無い。
- 計測そのものは挙動を変えない。timing が無いときは、どの mark も ContextVar を1回読むだけで終わる。
