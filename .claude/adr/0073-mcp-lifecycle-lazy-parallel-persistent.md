# ADR-0073: MCP サーバーの寿命管理 — owner task・static schema の遅延 spawn・読み取りツールの並列実行・プールの持ち越し

## Status: accepted

## Context:
#151。ターンごとに `McpPool` を作り、選ばれたサーバーを応答前に spawn している。本番では google-maps が 156 回 spawn されて呼び出し 0 回、context7 は 26/0、realestate は 7/0 だった。ターン準備の p50 は eager spawn なしで 0.75s、1 個で 2.51s、2 個以上で 5.34s。`mcp__*` の呼び出しはすべて直列。本番は `TOOL_SEARCH_ENABLED=true`・`TOOL_HOT_SET_STABLE=1`。bot の cgroup は MemoryHigh=600M / MemoryMax=900M で余裕は約 236 MiB、MCP の子プロセスも同じ cgroup に入る。

- `ClientSession`（と stdio transport）は AnyIO の TaskGroup を持ち、入ったタスクと同じタスクで出なければならない。これまでは spawn も終了もターンのタスクで直列に行っていた。eager spawn を `gather` にしたり、並列のツール呼び出しから lazy spawn したりすると、別タスクで入って親タスクで出ることになり、ターン終了時に `RuntimeError`（cancel scope を別タスクで exit）になる。テストで再現を確認した。
- `TOOL_HOT_SET_STABLE=1` では static schema のあるサーバーの live handle は hot set に使われず、tool は static schema から defer 広告される。つまり本番の google-maps / context7 / playwright などの eager spawn は、広告にも使われない純粋な無駄だった。

## Decision:
**A. owner task（`MCP_OWNER_TASKS`、既定 "1"）** — `McpPool.ensure_spawned` はサーバーごとに `mcp-owner:<key>` タスクを1本起動する。owner は自分の `AsyncExitStack` で `_spawn_one` を実行し、handle か起動時の例外を future で公開し、停止要求を待ってから同じタスクでスタックを巻き戻す。
- 同じ key への同時 `ensure_spawned` は1つの owner を共有する。待ち手は `shield` で待つので、1人がキャンセルされても共有の spawn は止まらない。起動失敗は全員に同じ例外で届き、次の呼び出しは従来どおり spawn をやり直す。
- ターンのスタックには pool ごとに callback を1つだけ積む。全 owner に停止を要求し（起動中ならその spawn をキャンセルする。部分的なスタックは owner タスク内で閉じる）、`await_cleanup_task` で全 owner の終了を待つ。終了処理は owner ごとに並行になる。閉じ始めた pool は新しい spawn を拒否する。
- `spawn_eager` は `gather(..., return_exceptions=True)` で並行に起動し、失敗は key ごとにログする。handle は完了順に入るので、逐次 warmup と同じ順に並べ直す（live tool の広告順は cache prefix の一部）。
- ログは `MCP spawned (eager|lazy): <key> (<n> tools) in <s>s`。eager 経路でも `(lazy)` と出ていた。旧文言を解析している script / docs / tests は無い。
- 起動失敗（起動タイムアウトを含む）は `ensure_spawned` で `RuntimeError("MCP server '<key>' failed to start (<例外の型>)")` に包む。tool loop では「ツールが 360 s でタイムアウト」ではなく、サーバーが起動しなかったというツールエラーになる。元の例外は `__cause__` と owner のログ `MCP spawn (<reason>) failed for <key>: ...` に残し、メッセージには設定や env を入れない。
- ready の後に owner が終わった（transport の異常終了など）サーバーの handle は使わない。同じターンの次の呼び出しで spawn し直す。失敗した呼び出し自体は再実行しない。
- "0" で従来のインライン spawn（呼び出し元のタスクで入る）に戻る。このとき eager の gather、B の MCP 並列実行、C の持ち越しも強制的に OFF になる。

**B. static schema があるサーバーの遅延 spawn（`MCP_LAZY_STATIC_SPAWN`、既定 "1"）** — `entry._eager_mcp_keys` は always-advertised に加えて `STATIC_MCP_TOOL_SCHEMAS` にあるサーバーも eager から外す。eager に残るのは static schema の無いサーバー（tavily、inshi-vault、evalsearch など）だけ。
- Tool Search OFF の経路（実行時の auto-off を含む）では、遅延にしたサーバーの tool を static schema から出す（key のソート順、同じ tool 集合）。後で呼び出しによって spawn された handle はその key では使わないので、ターン内の再構築でも文面は変わらない。
- schema が古い（live サーバーに無い tool を呼んだ）場合、`McpPool.call_tool` は live の `list_tools` に名前が無いことを確認して `LookupError` を投げ、通常のツールエラーとしてモデルに返す（`nextCursor` 付きで一覧が不完全なときは判定しない）。サーバーに増えた tool は dump を再生成するまで見えない。
- **フラグ切替で tools prefix（= prompt cache）が変わる条件**（コードから判定、テストで固定）:
  - Tool Search ON + `TOOL_HOT_SET_STABLE=1`（本番）: 変わらない。static schema のあるサーバーは live handle の有無にかかわらず hot set から外れ、static schema から defer 広告されるため、tools 配列は同一。
  - Tool Search ON + `TOOL_HOT_SET_STABLE=0`: セッションの key に always 以外の static schema サーバーが含まれるとき変わる。tool が live ブロック（`list_tools` の文面、spawn 順）から static ブロック（dump の文面と「いつ呼ぶか」ヒント、ソート順）へ移る。チャンネルごとに cache の作り直しが1回起きる。
  - Tool Search OFF: 同じ条件で変わる。live の文面・eager 順から dump の文面・ソート順に変わり、作り直しが1回起きる。加えて、以前は spawn に失敗したサーバーの tool は広告されなかったが、今は広告され、呼び出しがツールエラーになる。

**C. selector の地図語分割** — WEB の語は WEB から google-maps を除いた集合を選び、`_MAPS_TRIGGERS`（地図・経路・近くの・距離・所要時間・標高・行き方・最寄り 等。英語の distance / route / elevation は単語単位で照合し、router 等では選ばない）は google-maps を含む WEB 全体を選ぶ。B により誤選択のコストは schema のトークンだけなので、フラグは付けない。

**D. セッションの MCP key の上限（`MCP_SESSION_KEYS_MAX`、既定 10、"0" で無制限）** — `_resolve_session` のマージ（tools prefix がどのみち変わる場所）でだけ適用する。always 以外の key が上限を超えたら、今ターン選ばれておらず、always でもなく、このセッションで一度も呼ばれていない key をソート順に外す。「呼ばれた」は `_execute_tool` から `session_store._record_called_mcp_key` でメモリに記録する（永続化なし、freshness と一緒に消える。タイムスタンプが付かなかったターンの記録は TTL 後に消える）。

## Consequences:
- 本番（STABLE=1）では、選ばれた static schema サーバーの spawn がターン準備から消え、tools prefix は変わらない。spawn は実際に呼ばれたときだけ起き、その分の待ちは最初の tool 呼び出しに移る。
- Tool Search OFF / STABLE=0 の環境では、切替時に1回 cache が作り直される。広告文面が dump の文面になるので、サーバー更新時は `scripts/dump_mcp_tool_schemas.py` の再実行が前提。
- 再起動後は「呼ばれた」記録が無いので、上限を超えたマージでは古い key が外れやすい。外れた key の tool_use が履歴に残っていても、30 分の TTL リセット後と同じ状態で、再生は従来どおり動く。
- 上限の無い待ちが2つ残る（従来と同じで、今回は変えていない既知の挙動）。`spawn_eager` 全体には上限が無く、サーバーごとの startup timeout と後始末の時間だけ待つ。pool を閉じるときの `_wait_owners` にもタイムアウトが無く、owner の巻き戻りが止まれば閉じる処理も止まる。
- owner タスクはターンのタスクとは別に生きるが、寿命は pool（= ターンのスタック）に縛られる。ターンのキャンセルで spawn も止まり、子プロセスも owner も残らないことをテストで固定した。

## Decision (追補 1): 読み取り専用 MCP ツールの並列実行（`TOOL_PARALLEL_MCP`、既定 "1"）
- インストール済みの mcp SDK（1.30）は request id を同期的に採番し、応答をリクエストごとの stream に振り分ける。stdio transport の書き込みは writer タスク1本で直列化される。1つの session への同時呼び出しは安全。危険なのは gather の子タスクでの lazy spawn だけで、これは A の owner task で解消済み。`MCP_OWNER_TASKS=0` のときは MCP の並列を強制的に OFF にする。
- `CONCURRENCY_SAFE_TOOLS` は変えない。`CONCURRENCY_SAFE_MCP_TOOLS` に完全修飾名で列挙し、通常経路と text-form rescue 経路の両方で `name in CONCURRENCY_SAFE_TOOLS or is_parallel_mcp_tool(name)` を使う。static schema に `readOnlyHint` は無く、live の x-scraper は削除系ツールも出すので、サーバー単位では許可しない。対象は brave-search の全 6 ツール、x-scraper の検索・取得 4 ツール、yfj-quote / nikkei-indexes / polymarket / minkabu-fx の全ツール（説明を確認し、すべて取得系）、context7 の 2 ツール、google-maps の `maps_*`、mem0 の `search` / `list_all` / `query_observations` / `daily_summary`。`fact_history` はサーバーにあるが static schema に無く広告されないので含めない。全名が static schema に存在することをテストで固定した。playwright・realestate・nature-remo・scholarly・mem0 の `add` / `delete` / `log_observation` は直列のまま。
- 分割の意味は従来どおり。連続する safe ブロックを1バッチにして並列（全体 `Semaphore(10)`）、非 safe は単独で直列。結果の順序は tool_use の順。加えて、サーバーごとの上限を設ける（`TOOL_PARALLEL_MCP_PER_SERVER`、既定 4。コード内の上書きで x-scraper は 2、brave-search は 1。`TOOL_PARALLEL_MCP_CAP_<SERVER>`（例 `TOOL_PARALLEL_MCP_CAP_BRAVE_SEARCH=2`）で1サーバーの上書きを置き換えられる。全体の値が上限で、小さい方を採用）。上限はターンごとの limiter で、`entry._make_execute_tool` が作る executor が `pool.call_tool` を包む（rescue 経路も同じ executor を通る）。evidence の seq は `_run_one_tool` の冒頭で同期的に採番され、上限の待ちはその後なので、台帳の順序は崩れない。
- ツールごとのタイムアウトは executor（`tool_concurrency.call_mcp_limited`）がかける。スロットを取ってから `asyncio.timeout(tool_timeout_s(name, TOOL_CALL_TIMEOUT_S))` の中で `pool.call_tool(...)` を実行するので、同じサーバーの前の呼び出しを待った時間は数えない。この期限が切れたときだけ「`<tool> timed out after <N>s`」というツールエラーになる。呼び出しの中から出た `TimeoutError` はそのまま上げる（従来どおり `tool_execution` の上限超過として報告される）。`tool_execution` の `TOOL_CALL_TIMEOUT_S`（360 s）は待ちを含めた全体の上限として従来どおり残る。待ちはその少し手前（上限 − min(1 s, 上限の 10%)）で打ち切り、「`<tool> did not run: ...`」という別のエラーで一度も実行されなかったことを返す。スロットはタイムアウトでもキャンセルでも返し、取れなかった呼び出しは何も返さない。
- `TOOL_TIMEOUT_OVERRIDES` の初期値は `mcp__x-scraper__search_x: 120`（平均 34 s）。これはそれ自体が挙動の変更で、従来この呼び出しの上限は 360 s だった。並列化とは独立していて、`TOOL_PARALLEL_MCP=0` でも直列の呼び出しに 120 s がかかる。戻すフラグは `TOOL_TIMEOUT_OVERRIDES_DISABLED=1`。MCP クライアントはキャンセルをサーバーに送らないので、タイムアウト後も x-scraper はサーバー側でスクレイプを続ける。
- `tool_loop.py` / `tool_execution.py` は release gate の protected manifest で固定されている。一覧・フラグ・limiter・タイムアウトは新しい `services/claude_api/tool_concurrency.py` に置き、`tool_loop.py` の変更は import と呼び出し 2 か所に留めた。`tool_execution.py` は元のまま。リポジトリ所有者の判断で、`tool_loop.py` の manifest 行と `PROTECTED_EVIDENCE_DIGEST` を別コミットで再固定した（ADR-0054 と同じ形）。同じファイルを触る PR とはマージ時に再固定が要る。

## Consequences (追補 1)
- 同じターンの複数検索・相場取得は最長の1本分の時間で返る。x-scraper の同時実行は 2 本までなので、サーバー側の共有状態（ブラウザ・レート制限）への負荷は限定される。
- mem0 `search` は背景でヒットした記憶の再強化（metadata 書き込み）を起こす。1回の search 内でも既に並行で走る処理なので、並列化で新しい種類の競合は増えない。同じ記憶が同時に2回ヒットした場合、強化が1回分になることはありうる。
- サーバー上限で待つ時間がツールごとのタイムアウトから外れるのは、上書きのある search_x だけ。x-scraper を 3 本以上同時に呼んでも、3 本目は自分の実行に 120 s を使える。上書きの無いツールはタイムアウトが全体上限と同じ 360 s で、待ちも 360 s に含まれる。上限 1 の brave-search を1ターンで何本も呼ぶと、後ろの呼び出しは前の分だけ持ち時間が減り、待ちが上限近くまで延びれば「did not run」になる。
- brave-search の上限 1 は、本番の契約プランの秒間レート制限を確認していない状態での安全側の値。brave-search 同士は並列にならず（他サーバーとは並列）、プランを確認したら `TOOL_PARALLEL_MCP_CAP_BRAVE_SEARCH` で上げる。

## Decision (追補 2): ターンをまたいだサーバーの持ち越し（`MCP_POOL_PERSIST`、既定 "1"）
- `McpPool(persist=True)`（entry の `call_with_tools` だけが指定。テストで固定）は、ターン終了時に「今ターン呼んだ・失敗していない・対象の」サーバーの owner を `_kept_servers` に引き渡す。次のターンは spawn の前にそこから借りる。サーバーは引き続き自分の owner タスクにいて、閉じるのは常に `request_stop()` 経由（その owner タスク内で巻き戻る）。
- 対象は stdio と HTTP で共通の許可リスト1つ: `MCP_POOL_PERSIST_KEYS`（既定 x-scraper, yfj-quote, nikkei-indexes, polymarket, minkabu-fx, brave-search。"" で何も持ち越さない）。リストに無い HTTP サーバーも持ち越さない。対象外（リストより優先）: mem0（リクエストごとの観測スコープ）、playwright、書き込みをする github / inshi-vault、利用者ゲート付きの realestate / nature-remo / kanae-alarm / agentic-inbox、`OBS*` の env か `*obs-*` ヘッダーを持つ設定。
- 読み取り専用の呼び出しだけを受けたサーバーだけを持ち越す。追補 1 の `CONCURRENCY_SAFE_MCP_TOOLS` に無い呼び出しが1回でもあれば（借りたサーバーでも）、そのターンの終わりに閉じる。一覧は並列化のために作った取得系だけの一覧なので、一覧に無いツールは読み取りでも書き込みとみなす（安全側で、持ち越せる回数はその分減る）。例外・キャンセル・タイムアウトで終わった呼び出しも同じ（自動リトライはしない）。追補 1 の limiter で待っただけで実行されなかった呼び出しは pool の状態を変えない。
- 貸し出しは1つの key に1つ、同時に1ターンだけ。使用中なら借りずに新しく spawn し、終了時に重複分を閉じる（ターン間で1プロセスを共有しない）。設定（command・args・env・cwd・URL・ヘッダー全体）の sha256 が違えば借りずに spawn し、古い方を閉じる。貸す前に stdio の子の終了を確認し、`ping`（2 秒）に答えなければ閉じて spawn し直す。借りるのは `_config_for` を通した後だけなので、`available_configs`・`mcp_control` のスナップショット・restricted の空設定がそのまま効く。
- 借りたサーバーがターンの途中で死んだ（owner タスクの終了か stdio の子の終了）ら、自前の owner が失敗したときと同じに扱う。持ち越し対象の stdio は子プロセスを記録しているので、自前の owner も子の終了で失敗とみなす。そのターンでは使わず、持ち越しから外して閉じ、同じターンの次の呼び出しで新しく spawn する。transport が切れた呼び出し（`anyio` の Closed/Broken/EndOfStream、mcp の `CONNECTION_CLOSED`）は、借りたものならその場で外す。どちらも、失敗した呼び出しは `MCP server '<key>' lost its connection during the call (<例外の型>)` というツールエラーにする（transport の例外は文面が空のことが多い。コマンドラインや env は入れない）。
- 上限: `MCP_POOL_IDLE_TTL_S`（既定 300）使われなければ閉じる。`MCP_POOL_MAX_STDIO`（既定 2）を超えたら最後に使った時刻が古い stdio から閉じる（HTTP は数えない）。
- メモリ判定: cgroup v2 の `memory.stat` の `anon`（回収できるページキャッシュを含む `memory.current` ではなく無名メモリ。`anon` が読めなければ `memory.current`）が `memory.high` の 75% を超えたら、そのターンは何も持ち越さない。貸し出し・返却のたびにも判定し、超えていれば使われていない stdio の持ち越しをその場で閉じる。止めたときは INFO で1行（`MCP pool: memory anon at <N>% of memory.high (limit 75%); ... (<n> similar lines skipped since the last one)`）。判定は毎ターン走るので、行は1分に1回までにして、その間に出さなかった数を次の行に付ける。cgroup が読めない（macOS、cgroup v1、`memory.high=max`）ときは判定せずに持ち越す（fail open）。そのときの上限は `MCP_POOL_MAX_STDIO` の個数だけ。
- 登録と停止: bot は `set_kept_task_registrar(_runtime_resources.register_task)` を呼び、`RuntimeResources(before_cancel=close_kept_servers)` を渡す。registrar が無い呼び出し元（bot 以外・テスト）では何も持ち越さず、登録が拒否されたら（停止開始後）持ち越さない。停止時は受付を閉じてドレインし、新しいタスクを拒否した後、残りをキャンセルする前に持ち越し中のサーバーを `request_stop()` で閉じて巻き戻りを待つ。この待ちは強制キャンセルの時間枠（`SHUTDOWN_FORCE_CLEANUP_TIMEOUT_S`）を残りのキャンセルと共有する（同じ期限を使うので、停止が枠1つ分延びることはない）。超えたら残りと一緒にキャンセルされる。
- "0" または `MCP_OWNER_TASKS=0` でターンごとの寿命に戻る。

## Consequences (追補 2)
- 続けて同じ検索・相場サーバーを呼ぶターンでは spawn（Context の計測では 1 個あたり約 1.8 s）が消え、代わりに ping 1 往復が入る。本番での効果は未計測。
- 常駐分のメモリ（stdio 最大 2 個 + HTTP 接続）が bot の cgroup に残る。判定を超えた後も、持ち越し中のものは次の貸し出し・返却か TTL・LRU まで残る。
- 子プロセスを記録しない owner（持ち越し対象外のサーバー、persist OFF）は、owner タスクが終わったときだけ失敗とみなす（追補 2 以前と同じ）。子が終わってもタスクが残っていれば、そのターンの以降の呼び出しは同じ handle を使い、サーバー名付きのエラーか、応答待ちのタイムアウトになる。
- 固まった持ち越しサーバーのコストは、次に借りるターンの ping 待ち 2 秒と spawn し直し。ping に答えるが内部状態が壊れたサーバーは検出できず、呼び出しが失敗したターンの後で閉じる。
- owner タスクは作ったターンの contextvars のコピー（request id など）を持ったまま、最長 TTL まで生きる。後のターンで借りたサーバーのログには最初のターンの値が付きうる。
- 長く生きるプロセスは、bot が SIGKILL されたときに取り残される可能性がターン単位より高い（後始末は従来の stdio transport と同じ）。
- 未検証: stdio の子プロセスが TTL・LRU・停止で実際に終了し、ゾンビが残らないことは、macOS 上の偽の transport でしか確かめていない。Linux へのデプロイ後に、`MCP pool: keeping <key> for later turns`、`MCP pool: closing kept <key> (<理由>)`、`MCP reused (kept): <key>`、`MCP kept <key> did not answer a ping`、`MCP pool: memory ... of memory.high` の各行と、bot の cgroup 内の MCP 子プロセスの数を見る。
