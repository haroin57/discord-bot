# ADR-0069: opt-in のメモリプロファイラ（KANAE_MEMPROFILE）と per-request client の共有

## Status: accepted

## Context:
#145。かなえ本体（`discord-bot-kanae-claude`）が 12/12〜12/21 の約9日で `memory peak 602.6M` / `memory swap peak 3.1G` に達した。`MemorySwapMax=infinity` のため OOM にならず、上限を超えた分が swap に逃げ続けていた。

- `ptrace_scope=1` なので py-spy / memray を外から attach できない。プロセスの内側から測る手段が無い。
- 静的レビューでは、1日あたり数百 MB 増える無制限のモジュールレベル構造は見つからなかった。outbox は 256 件で頭打ち（本番ファイルは 8.7 日分で 256 件、すべて terminal）、`session_registry` は `MAX_SESSIONS`、`_channel_semas` は 500 件の LRU で、いずれも上限がある。
- 一番強い容疑は per-request の資源。`make_api_client()` がターンごと（auth retry・failover の再構築のたびにも）新しい `httpx.AsyncClient(http2=True)` と `ssl.create_default_context()` を作り、誰も close していなかった。SSLContext は CA ストアを丸ごと読み込むので、生きている1個あたり約 0.85 MiB の native メモリを使う（このサーバーで実測）。HTTP/2 の接続と TLS の状態は、サーバーが idle socket を切るまで event loop に登録されたまま残る。
- ただし outbox から見ると、受け付けたターンは1日約30件しかない。1日 400 MB を per-turn の資源だけで説明するのは無理がある。残りは実測しないと特定できない。cgroup には Bash ツールのコマンドや、リクエストごとの MCP stdio サーバーといった子プロセスも入る。swap のピークがメインプロセスのものか子プロセスのものかも、まだ分かっていない。

## Decision:
**A. opt-in プロファイラ `services/memprofile.py`**
- `KANAE_MEMPROFILE=1` のときだけ有効にする。`bot.on_ready` は env を見てから import するので、無効のときはモジュールも `tracemalloc` も読み込まれず、task も起動しない（overhead ゼロ）。
- 有効時は1本の背景 task で次の2つを回す。
  - **gauge**（`KANAE_MEMPROFILE_GAUGE_INTERVAL_S`、既定 300s）: `/proc/self/status` の RSS / anon / swap、unit の cgroup の `memory.current` / `memory.swap.current` / `pids.current`、open fd 数、`gc.get_count()`、asyncio task 数、traced heap、既知レジストリの件数を出す。レジストリは `sys.modules` にある場合だけ測り、プロファイラ側からは import しない。cgroup の値とプロセス自身の値を並べることで、メインプロセスの増加と子プロセスの増加を見分けられる。
  - **snapshot**（`KANAE_MEMPROFILE_INTERVAL_S`、既定 1800s）: `tracemalloc.start(KANAE_MEMPROFILE_FRAMES=25)` のスナップショットを取り、traceback 単位の増分上位 `KANAE_MEMPROFILE_TOP_N`（既定 25）を出す。比較対象は「前回」と「起動時」の2つ。型ごとのオブジェクト数の上位 30 も入れる。結果は `BOT_STATE_DIR/memprofile/memprofile-<ts>-<seq>.json`（mode 600、atomic write）に保存し、最新 `KANAE_MEMPROFILE_KEEP`（既定 48 = 24h 分）件だけ残す。
- ログはどちらも `[MEMPROFILE]` で出す。人が読む要約は message に、構造化したデータは `extra["memprofile"]` に入れる。
- メモリに常駐させるスナップショットは「前回」の1つだけにする。起動時の baseline は `baseline.snapshot` としてディスクに dump し、比較するたびに load して捨てる。take_snapshot / compare / 書き込みは `asyncio.to_thread` で実行する。
- 失敗したときは、例外をログに出してプロファイラを止める（自分で start した場合だけ `tracemalloc.stop()`）。bot は落とさない。

**B. 見つかった per-request / 無制限構造の修正**
- `oauth_manager`: SSLContext はプロセスに1つ、`httpx.AsyncClient` は event loop ごとに1つにして、すべての `AsyncAnthropic` で共有する。認証トークンは AsyncAnthropic のヘッダ側にあり transport には無いので、アカウントが切り替わっても共有して問題ない。close 済みのクライアントや別の loop を検出したら作り直す。running loop の外ではキャッシュしない。
- `second_opinion`: 呼び出しごとの `AsyncOpenAI` を `async with` で確実に close する。
- `compaction._compact_locks` / `guild_context._hydrate_locks`: `WeakValueDictionary` にする。lock は保持しているか待っている間だけ生きている。
- `session_store`: 書き込みのたびに TTL 切れの freshness と、それに紐づく sticky pin を掃除する。timestamp が無い sticky は実行中のターンのものなので残す。
- `mem0.priming._buffer` / `mem0.graph._top_entities_cache`: 書き込み時に期限切れのキーを掃除する。

## Consequences:
- 既定は OFF なので本番の挙動は変わらない。ON にすると tracemalloc の overhead が乗る。frames=25 では traced heap と同じくらいの追加メモリと、数割の CPU 増を見込む。調査が終わったら OFF に戻す前提。
- 24h 動かせば 48 個のレポートが残る。`since_start` の上位 traceback から増加の発生源を特定できる。tracemalloc は Python のアロケータしか追えない。そのため、gauge の RSS は増えているのに traced が平らなら、native（SSL・C 拡張）や断片化が原因だと切り分けられる。
- per-request の httpx / SSL を共有したことで、ターンごとの native メモリの churn と残留接続が無くなる。接続も再利用されるので、TLS ハンドシェイクが減って速くなる。
- `session_registry` の `_invalidated_providers` / `_validated_providers` は意味のある状態（無効化フラグ）なので、掃除していない。消すと無効化したはずの continuity が復活する。channel × admin 数で頭打ちになる。
- チャンネル単位のスカラー dict（`loop_observability._last_context_tokens`、`btw._btw_counts`、`record._last_mem0_record_at` 等）は、bot が見えるチャンネル数で頭打ちで、1件数十 B なので変えていない。プロファイラの gauge で件数を監視する。
