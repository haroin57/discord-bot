# ADR-0074: mem0 MCP の `add` を durable outbox に積み、bot の worker が抽出する

## Status: accepted

## Context:
#151 の A1。モデルが呼ぶ `mcp__mem0__add` は Mem0 の抽出パイプライン全体（抽出 LLM → dedup → insert）をツール呼び出しの中で await している。本番では 48 回の呼び出しが平均 21.4 秒、合計 1,025 秒かかり、その間ターンが止まっていた。

- Claude route の mem0 MCP サーバーはターンごとの stdio 子プロセス（`config.MCP_SERVERS_MEMORY["mem0"]`）で、ターン終了の約 2 秒後に kill される。子の中のキューはターンを越えて生き残れない。
- 同じ `mcp_mem0_server.py` は共有 HTTP daemon（`mcp-mem0-shared`）として他のクライアントにも使われている。こちらは今回、同期のまま変えない。
- ツールの説明文と `static_mcp_schemas.json` を変えると cache される prompt prefix が変わるので触らない。

## Decision:
- `services/mem0/add_outbox.py` を追加する。
  - `enqueue`: 1 呼び出し = 1 JSON ファイル。0700 のディレクトリに mode 0600 で atomic write する。ファイル名は (user_id, request_id) のハッシュ。request_id が無いときは内容全体のハッシュにする。キューに残っている同じジョブの再 enqueue は no-op。中身は同期経路が `add_memories` に渡す messages / user_id / metadata（provenance）そのまま。入力の検証は enqueue の前に同期経路と同じコードで行う（128k 文字超などは従来どおり `(rejected: ...)`）。件数が `MEM0_ADD_OUTBOX_MAX_JOBS`（既定 500）に達していたら `OutboxFull` を返し、サーバーは同期経路で保存する。
  - `drain_worker`: bot プロセスで 1 本だけ動く。due になったジョブを古い順に 1 件ずつ処理する。`add_memories` を呼ぶ前に attempt を書き込み、成功したらファイルを消す。失敗したら 60 秒 × 2^(n-1)（上限 30 分、provider の Retry-After を下限）後に再試行する。`MEM0_ADD_OUTBOX_MAX_ATTEMPTS`（既定 5）回失敗したら `dead/` に移す。同じ入力で必ず繰り返す provider エラー（`bot_record._classify_provider_failure`、#103）は 1 回目で `dead/` に移す。読めない／形の壊れたファイルも `dead/` に移す。
  - ログに出すのは job id（ハッシュ）・attempt・経過時間・結果だけ。記憶の本文と user id は出さない。
- `mcp_mem0_server.add`: 検証はそのまま。`MEM0_MCP_ADD_ASYNC` が `"0"` 以外で、かつ `MEM0_ADD_OUTBOX_DIR` があるときだけ enqueue して `queued for background extraction (job=<id>); ...` を返す。enqueue が失敗したらログを出して同期経路に落ちる。それ以外の経路は従来と同一。
- `config.MCP_SERVERS_MEMORY["mem0"]["env"]` に `MEM0_ADD_OUTBOX_DIR=<STATE_DIR>/mem0_add_outbox` を足す。bot が spawn する stdio 子だけが持つので、共有 HTTP daemon は同期のまま。
- `bot.on_ready` で、他の Mem0 worker と同じ `_track_task` から `drain_worker` を起動する（shutdown で cancel される）。mem0 が bot 所有の stdio 子として構成されていない（remote 置換など）ときは、enqueue する者がいないので起動しない。
- kill switch: bot の env に `MEM0_MCP_ADD_ASYNC=0`（`MEM0_*` は子の env にコピーされる）。他の変更は不要で、完全に同期の挙動に戻る。worker は残っているジョブを捌くために動き続ける。

## Consequences:
- ターンは抽出を待たなくなる（1 呼び出しあたり平均約 21 秒の短縮）。
- **配信は at-least-once**。`add_memories` の実行中に bot が落ちる・shutdown で cancel されると、そのジョブは再起動後にもう一度実行され、二重に抽出されることがある。再抽出で出た事実の重複は、どちらの経路でも near-dup dedup（cosine + LLM 判定）が吸収する。alpha 経路ではさらに request_id を event id として記録するので、同じ request_id の再実行で既存の事実の mention を二重に数えない。厳密な exactly-once ではない（言い換えられた事実が dedup をすり抜けることはある）。
- 抽出が bot プロセスで走るようになるので、legacy 経路のプロセス内 insert ガード（`ingest._INSERT_SEEN`、直近 8000 件）が MCP 由来の add にも効く。bot の起動後に一度 insert した事実と完全に同じ文面は、削除した後でも再起動まで insert されない（ターンごとの子プロセスでは毎回空だった）。
- `dead/` のファイルを outbox に戻すと 1 回だけ再試行される（attempt が上限を超えているため、失敗すればまた `dead/` に行く）。
- モデルは抽出の失敗を見なくなる。失敗はログと `dead/` に残る。`dead/` は自動で消さないので、運用で確認して片付ける。
- 同じターン内の `search` では、いま add した事実はまだ見つからない（drain が終わるまで）。
- alpha 経路で、抽出容量を超える `user_message`（bot の既定設定で 9.3 万文字超。上限の 12.8 万文字までの間）を request_id なしで add すると `request_id_required_for_long_input` になる。同期経路ではモデルが request_id を付けて再試行できたが、outbox では決定的エラーとして即 `dead/` に行く。
- ジョブを失っても事実まで失うとは限らない。admin のターンは配信後に turn outbox → `bot_record.record_turn` で Mem0 batch に積まれ、batch が満杯（`MEM0_BATCH_SIZE`、既定 10）になるか「覚えて」系の発言で ingest される。ただし、モデルが `add` に渡す本文はそのターンの発言そのものとは限らない（要約や前の文脈）。また batch は満杯になるまで ingest されない。
- 同じ stdio 構成は Codex の MCP parity bridge（`CODEX_MCP_PARITY_ENABLED`、既定 OFF）も spawn する。ON にすると、そちらの `add` も同じディレクトリに積まれ、同じ bot プロセスが drain する。
