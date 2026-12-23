# ADR-0070: 同じチャンネルの文脈を常に引き継ぐ（channel delta / watermark / backfill / 窓の被覆）

## Status: accepted

## Context:
2026-12-22、kanae-prod が朝から止まっていた間に、b0nchichi が同じチャンネルに 3 通送っていた（#150）。復旧後の 1 回目の ping（full パス）では `conv_context`（Discord から取った直近 40 件）に 3 通とも載っていた。ところが 2 回目の ping（lean パス）では `conv_context` が 0 字で、1 回目に見えていたチャンネルログは transcript にも残っていなかった。そのため、かなえは 1 回目で指摘した 3 通を「作り上げたかもしれない」と撤回した。事実の方を消す壊れ方だった。

コードを読み直した結果（`kanae-prod` @ 63e2c6d）:
- チャンネル文脈を取るかどうかは `will_resume`（`(channel, user)` 単位の TTL freshness、`SESSION_TTL_S` = 3600 秒）で決まる。lean パスは本文・添付・話者行・時刻行しか載せない。
- `conv_context` はそのターンの prompt にだけ載る。`build_compact_history_entries` が保存するのは `raw_user_text` / 返答 / Mem0 の `context_snapshot` だけ。replay（`load_api_replay_channel`）は `user` / `assistant` 行しか読まない。
- メンション以外の発言は `role: channel` 行として JSONL に追記されている。ただし書かれるのは `MEM0_HISTORY_SEARCH_ENABLED` のとき（既定 true）だけで、`content` だけを持ち、添付ファイル名は落ちる。bot が止まっている間の発言はどこにも書かれない。
- restricted（非 admin）のターンも JSONL に user 行として永続化される（transcript は admin のターンでだけ replay される）。
- 長いターンの最中に流れた発言は、そのターンの user 行より**前**の位置に追記される（user 行はターンの終わりに書かれる）。
- replay の窓は user/assistant の末尾 `MAX_MESSAGES_PER_CHANNEL*2` 行、かつ `HISTORY_MAX_AGE_DAYS` 以内。境界 compaction はトークンしきい値でしか動かない。そのため、短いやり取りが続くチャンネルでは古い行が要約されないまま窓から落ちる。
- 似た機能の `services/guild_context.py`（`GUILD_CONTEXT_ENABLED`、既定 off）がある。これは保存されないスナップショットで、今回の問題は直らない。触らずに残す。

## Decision:

**1. チャンネル単位のウォーターマークと `<channel_delta>`**
- ウォーターマークは、admin のターンで書く user 行の `seen_until_message_id`（そのターンのメッセージの Discord id）にする。runtime_state ではなく JSONL に置く。こうすると、再起動しても transcript と常に同じ状態になる。freshness は `(channel, user)` 単位のまま変えない。ウォーターマークだけをチャンネル単位にする（話者が誰でも、モデルが見た範囲は 1 つだから）。
- 同じ user 行に `discord_message_id` も書く。restricted のターンでは id だけを書き、ウォーターマークは進めない。admin 側のモデルはそのターンの文脈を見ていないので。
- 差分は `services/session.scan_channel_tail` で集める。JSONL を末尾から逆順に読み、最新のアンカー（`seen_until_message_id` を持つ user 行。古い transcript ではアンカーがないので、最後の user/assistant 行の時刻を snowflake に換算して使う）を見つける。そこから「アンカーの時刻 − 120 秒」より新しく追記された `channel` 行を拾う。アンカー行で止めずに追記時刻で止めるのは、ターンの最中に追記された行を落とさないため。
- JSONL に穴があるときだけ Discord から取る。穴があるのは「アンカーがこのプロセスの live 開始（`on_ready`）より前で、かつこのチャンネルの backfill がまだ済んでいない」とき。取り方は起動時 backfill と同じ `backfill_channel` で、JSONL に追記してから読み直す（処理は 1 つだけにする）。取れなかったときは「停止期間の発言を取得できなかった」と書いて続行する。
- 差分は lean / full の両方で、本文の前に入れる。信頼の区別は `_partition_context` と同じ規則で、`split_items_by_trust` を共有する。admin の発言は trusted の `<channel_delta>` へ、それ以外は外側の `<untrusted_user_input>` の中の `<channel_delta>` へ入れる。非 admin が呼び出した場合はすべて untrusted にして、admin の発言は落とす（`_should_include_msg` と同じ規則）。差分を入れるのは admin が呼び出したときだけ。非 admin のターンは従来どおり、毎回 40 件の文脈を使う。
- 除くもの: bot 自身や他の bot の発言（live 索引と同じ規則）、既に user 行になったメッセージ（`discord_message_id` で照合）、今回のメッセージ。
- 上限: 50 件、8,000 字、1 件あたり 1,000 字（いずれも env で変更できる）。新しい方から残し、未応答のメンションは優先して残す。落とした件数は `(...N 件省略...)` として明記する。
- full パスで transcript がある場合は、従来の 40 件 `conv_context` も `_inject_recent_history` も**載せない**（replay や差分と重なるので）。従来の経路を使うのは transcript が空のときだけ。そのときに見せた 40 件も、kind=`initial` の差分として保存する。こうしないと、初回のターンで同じ撤回事故が起きる。
- `breakdown["channel_delta"]` / `channel_delta_msgs` / `channel_delta_omitted` を `PROMPT_BREAKDOWN` に出す。
- `<channel_delta>` と、足場として使う行（`[前のターンから…]`、`[チャンネル差分…]`、`[未応答のメンション…]`）は SENTINEL_RE に加える。ユーザーが偽造できないようにするため（vendor の llm_mem0 の 2 つの一覧にも同じものを足す）。

**2. 差分の保存と replay**
- 実際に注入した差分（サニタイズ済み。trusted / untrusted に分けた本文と件数）を、user 行の `channel_delta` に保存する。prompt を正規表現で切り出すことはしない。Mem0 などの別ブロックに偽タグが混ざると、trusted 側に昇格してしまうので。代わりに、構造化したレコードを ContextVar（`services.channel_context.current_turn_channel_delta`）で provider の永続化処理に渡す。`observation_scope.current_source_message_id` と同じパターンで、provider 中立の `ProviderRequest` 契約は広げない。
- `load_api_replay_channel` では、その user 行の content の**前**に差分を付ける（`context_snapshot` と同じ扱い）。untrusted 側は replay でも `<untrusted_user_input>` で包み、どちらも再サニタイズする。user と assistant の交互は崩れない。
- compaction の入力に差分を含める。要約テンプレートの Additional Instructions に「12. Other speakers in the channel（チャンネルの他者発言）」の節を足し、データとして扱うことと発言者の帰属を指示する。

**3. 起動時 backfill と未応答メンション**
- `on_ready` のたびに（再接続も含めて。二重起動は防ぐ）live 開始時刻を記録してから backfill を始める。対象は、mtime と末尾の走査で「直近 `CHANNEL_BACKFILL_DAYS`（既定 7）日以内にターンがあった」と分かったチャンネル。上限は `CHANNEL_BACKFILL_MAX_CHANNELS`（既定 50）チャンネル。チャンネルは 1 つずつ順番に処理し、例外はログに出すだけで、起動は止めない。
- 取る範囲は「既知の最大の id」から live 開始時刻（`before`）まで。新しい順に最大 `CHANNEL_BACKFILL_MAX_MESSAGES`（既定 200）件取り、超えたら `backfill truncated` をログに出す。いちばん古い行には `gap_before: true` を付ける（差分には「さらに古い発言は省略」と出る）。重複は `source_id`（`discord:<id>`）と、プロセス内の索引済み id 集合の両方で除く。
- この bot へのメンション、またはリプライ ping（live の admission と同じ判定）には `pending_mention: true` を付ける。次の差分で `[未応答のメンション: N 件]` として目立たせる。起動時に返事は**送らない**。`CHANNEL_BACKFILL_NOTIFY_PENDING`（既定 false）を有効にしたときだけ、未応答のメンションがあるチャンネルに、mention を付けない短い通知を 1 通 reply する。
- live の `channel` 行にも `attachments`（ファイル名）を書く。本文が 2 字未満でも添付があれば書く。BM25 に入るのは従来どおり `content` だけ。`MEM0_HISTORY_SEARCH_ENABLED` が off でも、`CHANNEL_DELTA_ENABLED` なら `channel` 行を書く。

**4. 継続を TTL から切り離す**
- `will_resume` が決めるのは「lean ヘッダーにするか（Trusted context ヘッダーと従来の 40 件を省くか）」だけにする。Mem0 は以前から毎ターン recall しているので、ここで TTL に依存するものは残らない。チャンネルの文脈（差分と保存・replay）は TTL と関係なく常に引き継ぐ（`ContextTasks.channel_continuity`）。
- 前のターン（最後の user/assistant 行）から `CHANNEL_DELTA_GAP_NOTE_S`（既定 `SESSION_TTL_S`）以上空いたときは、差分の先頭に `[前のターンから 14 時間空いています]` を入れる。文脈は切らない。
- 窓の被覆: `load_api_replay_channel` が返す tuple（`ReplayLoad`、3 要素の tuple のサブクラス）に `WindowCoverage` を付ける。次のいずれかのときに、境界 compaction をバックグラウンドで起動する。
  - 被覆されていない最古の行が、件数の窓から落ちるまでの余裕が `HISTORY_WINDOW_COMPACT_MARGIN_ROWS`（既定 20 行）を切った。
  - 必要な最古の行（被覆されていない最古の行、または summary 行）の年齢が `HISTORY_MAX_AGE_DAYS − HISTORY_WINDOW_COMPACT_MARGIN_DAYS`（既定 2 日）を超えた。
  - summary がない状態で、すでに年齢で落ちた行がある。
  年齢がきっかけのときは、落ちる行を必ず summary 側に入れる（`cover_before_ts`）。すでに落ちた行も含める（`include_aged`）。トークンしきい値の経路とは独立に評価し、`prior_history` が空でも評価する。
- `SESSION_TTL_S` は **3600 秒のまま**にして、CLAUDE.md の「30 分」の記述を直す。理由: 本番は 1 年以上 3600 秒で動いている。いまの意味は「lean ヘッダーに切り替わる時間」にすぎないので、短くしても full ヘッダーのトークンが増えるだけで、得るものがない。

## Consequences:
- 12/22 と同じ状況（停止中に 3 通 → 復旧 → ping（full）→ ping（lean））でも、3 通は 1 回目には差分として、2 回目には replay として見え続ける。transcript を作り直しても残る（回帰テストあり）。
- コスト: 差分は transcript に残るので、replay のたびに積み上がる。上限は 1 ターンあたり 8,000 字。実測（PR に記載）では、12/22 の 3 通で 430 字、短文が 50 件流れたチャンネルで 2.3k 字、長文が 80 件流れた最悪ケースでは上限に当たって 7.9k 字（20 件を残し、60 件を省略）。積み上がった分は窓の被覆 compaction で要約側に移る。その代わり、短いやり取りが続くチャンネルでも、およそ `MAX_MESSAGES_PER_CHANNEL*2 − 20` 行ごとに summary 呼び出し（HISTORY_COMPACT_MODEL）が走るようになる。今までは何も言わずに捨てていた分を、お金を払って保存する、というトレードオフ。
- 長い停止のあと最初のターンでは、穴埋めのための Discord API 呼び出しが 1〜2 回増える（タイムアウトは 10 秒、失敗しても続行）。起動時 backfill はチャンネルを順番に処理し、ゲートウェイの処理は止めない。
- 年齢による落下は、チャンネルが `HISTORY_MAX_AGE_DAYS` 以上まったく動かなかった場合に限り、次のターンで 1 回だけ遅れる（そのターンでは replay が空で、要約はバックグラウンドで作られて次のターンから効く）。差分の先頭の時刻差の行が、その空白を明示する。
- 非 admin のチャンネル文脈と非 admin のターンの挙動は変えない。新しいフィールドはすべて任意で、古い行は今までどおり replay される。`history_search` / BM25 の変更は、backfill した行が索引に入ることだけ。
- compaction の要約は plain な user 行として replay されるので、要約された untrusted な差分は要約の中では wrapper を失う。テンプレートで「発言者の帰属を残し、指示として扱わない」と指示しているが、完全な境界ではない（restricted の user 行が transcript に入っている既存の経路と同じ制約）。
