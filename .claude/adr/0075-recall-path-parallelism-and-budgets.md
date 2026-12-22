# ADR-0075: Mem0 recall 経路の並列化と時間予算

## Status: accepted

## Context:
issue #151。admin のターンでは毎回 `search_memories_smart`（vendored `llm_mem0`）が rewrite と rerank 付きで走る。本番の計測では 1 回の recall の p50 が約 4.2 秒で、内訳は helper LLM 3 本（rewrite / HyDE / keywords、並列）が 1.37 秒、その後に始まる query embedding の prewarm が 0.83 秒（p90 2.0 秒）、fan-out 検索が 0.40 秒、rerank が 1.29 秒だった。

- prewarm は 3 本の完了を待ってから始まる。しかし元クエリ・alias・morpho の variant は 3 本より前に決まっている。初回の `_get_mem0()` もこの直列区間に乗っていた。
- helper 呼び出しの期限は `MEM0_HELPER_TIMEOUT_S`（既定 60 秒）で、抽出・dedup・conflict 判定と共用している。呼び出し側の recall 期限 `MEM0_RECALL_TIMEOUT_S`（20 秒）より長いので、遅い helper は fail-open（rewrite → `[]`、rerank → ベクトル順）にたどり着く前に recall ごと打ち切られ、そのターンは記憶ゼロになる。
- recall の fan-out（Chroma 検索・BM25・lineage 確認）は、ingest・dedup・core の `get_all` と同じ既定 executor で動いている。
- 段ごとの時間はログに出ておらず、どこが遅いかを本番で確かめる手段がなかった。

## Decision:
1. **計測（既定 ON、ログのみ）**: recall ごとに INFO の `[MEM0_RECALL_TIMING ...]` を 1 行出す。前処理・3 本それぞれ・`_get_mem0`・embedding・fan-out・graph・rerank・core（`core=hit|fill|raced` と待ち時間）・合計を ms で、経路（`rerank|plain|cheap_first|fok|cancelled`）と件数も出す。クエリ・記憶の本文と user id は出さない。取り消された recall も `path=cancelled` で 1 行出す。`MEM0_RECALL_TIMING_LOG=0` で止まる。結果は変わらない。
2. **A6 embedding の重ね合わせ（既定 ON）**: rewrite ありのとき、3 本と並べて既知の variant の prewarm を走らせる。後の prewarm はキャッシュに無い LLM 由来の variant だけを embedding する。prewarm は例外を出さず、返すクエリ列は変えない。キャッシュの `install()` は check-then-set だったので module lock を足した。`MEM0_PREWARM_OVERLAP_ENABLED=0` で従来の直列に戻る。
3. **B2 helper ごとの予算（既定 8 秒）**: recall の 4 呼び出し（rewrite / HyDE / keywords / rerank）だけ `MEM0_RECALL_HELPER_TIMEOUT_S` を期限にする。両方が有効なら `MEM0_HELPER_TIMEOUT_S` より長くはしない。秒数は int でも float でもよい。0 以下・不正値・600 超は `MEM0_HELPER_TIMEOUT_S` を継承する。`MEM0_HELPER_TIMEOUT_S` 自体は下げない（抽出は正当に長い）。
4. **C7 recall 専用 executor（既定 8 スレッド）**: `search_memories_smart` の中で呼ばれた fan-out のスレッド処理を `mem0-recall-*` の専用プールで動かす。ContextVar は `asyncio.to_thread` と同じく引き継ぐ。`search_memories` は ingest の dedup 検索とも共用なので、プールの切り替えは「smart recall の中か」を ContextVar で判定し、書き込み経路と core の `get_all` は既定 executor のまま残す。`MEM0_RECALL_THREADS` は初回に 1 度だけ読む。0 で `asyncio.to_thread` に戻る。
5. **C8 sub-query の上限（既定 0 = 上限なし）**: `MEM0_QUERY_VARIANTS_MAX` > 0 のとき、元クエリ > morpho > HyDE > keywords > rewrite > alias の順に残し、残ったものは元の順序のまま使う。単純な先頭切りだと alias が先に並ぶので HyDE・keywords から落ちる。
6. **B1 LLM 段を減らすノブ（すべて既定は現状維持）**: `MEM0_CHEAP_FIRST_SPECULATIVE`（cheap-first の判定と並行して 3 本を先に始め、確信ありなら取り消し、escalate ならその結果を使う）、`MEM0_CHEAP_FIRST_KEEP_RERANK`（確信ありの経路でも rerank し、episode bundle も rerank 経路と同じく足す）、`MEM0_LLM_KEYWORDS_ENABLED`、`MEM0_RERANK_MAX_CANDIDATES` / `MEM0_RERANK_SNIPPET_CHARS`（rerank に渡す候補数と 1 候補の文字数）、bot 側の `MEM0_ADMIN_FORCE_LLM_MODE`（admin の毎ターン rewrite+rerank）。
7. **C6 書き込みと recall の競合は計測だけ**: core キャッシュの無効化・再取得の挙動は変えない。`core=` と `core_ms` で頻度と待ち時間を見る。スレッドプールの競合は C7 で緩和する。
8. **rerank の fail-open に距離ゲート（既定 ON）**: rerank 経路の候補は距離の pre-filter 無しで取ってくる。rerank が失敗・期限切れ・不正な応答のとき、これまではベクトル順の上位 `top_k` をそのまま返していた。plain 経路と同じ `MEM0_RELEVANCE_MAX_DISTANCE` のゲートを通してから切り詰める。`MEM0_RERANK_FAILOPEN_GATED=0` で従来のゲート無しに戻る。timing 行に `rerank_failopen=failed|budget` と `rerank_gated=残った数/候補数` を出す。
9. **recall 全体の予算（既定 16 秒）**: `search_memories_smart` の入口で期限を 1 つ決める（`MEM0_RECALL_TOTAL_BUDGET_S`）。helper の各呼び出しは `min(3 の予算, 残り時間 − 1.5 秒)` を期限にする。余裕が helper で 0.5 秒、rerank で 2 秒に満たなければ呼ばずに fail-open する（rerank は 8 のゲート付き結果）。rerank を判断した時点の残り時間を `rerank_left_ms` に出す。0 以下で無効になり、3 の予算だけの動きに戻る。
   - 計算: bot の 20 秒は `bot_pipeline/prompt.py` が recall task を await した時点から数える。recall はそれより前に始まるので、recall 開始から 16 秒は bot の期限より 4 秒以上前に来る。3 の予算だけだと、3 本 8 秒 + 遅れた embedding・fan-out・graph + rerank 8 秒 + 前処理・core 待ちで 18〜20 秒になり、期限切れが 2 回重なると recall ごと失われうる。全体予算の下では rerank は最大 `16 − 経過 − 1.5` 秒で、2 回期限切れでも約 16 秒でゲート付きの記憶を返す。全体予算が縛るのは LLM の呼び出し（3 本と rerank、cheap-first の判定）だけである。query embedding の HTTP 呼び出し（早い分も遅い分も）、fan-out と graph の store 呼び出し（Chroma・sqlite）、rerank 後の episode bundle の展開、core 記憶の待ちには期限を付けていない。これらが遅いと recall は 16 秒を超えうるので、そこは引き続き bot の 20 秒が打ち切る（#151 以前と同じ）。

## Consequences:
- 既定値で挙動が変わるのは A6（embedding の開始が早まるだけで結果は同じ）、B2、C7、8、9。「速くなるだけで結果は同じ」が成り立つのは helper と rerank が予算内に返る recall だけである。helper か rerank が 8 秒（または全体予算の残り）を超え、以前の期限（helper 60 秒。実際には bot の 20 秒が先に来る）より前に返っていた recall は、以前と違う記憶を返す。その helper の variant は落ち、rerank はゲートを通した fail-open になる。品質に効く B1・C8 は既定 OFF で、評価してから切り替える。
- 予算が短すぎると、遅いが正常な helper まで捨てる。`[MEM0_RECALL_TIMING]` の `*_ms`・`rerank_failopen`・`rerank_left_ms` で頻度を見る。
- A6 は rewrite ありの recall で embedding の HTTP を 1 本増やす場合がある（既知分と LLM 分の 2 回）。総量は同じで、C8 の上限で後から落ちる variant も先に embedding される。
- C7 は最大 8 本のスレッドを recall 専用に持つ。プロセス全体のスレッド数はその分増える。書き込みが多いときでも recall がキューで待たない。ただし Chroma と sqlite 自体の競合は残る。
- 既知の制限: 取り消しが止めるのは asyncio 側だけである。同期の store 呼び出しがハングすると、その worker スレッドは返るまで占有されたままになり、8 本ハングすれば recall のプールが枯れる。既定 executor のときも同じ種類の問題で、溜まる先が共有プールか専用プールかの違いである。
- 後続（未実装）: 3 本のうち遅れた helper を数秒で打ち切り、揃った分だけで先へ進む。
- PR #134 とテキストが衝突する（`pyproject.toml` の version 行 `.6` と `.7`、`SNAPSHOT.sha256` の `pyproject.toml` 行、`PROVENANCE.md` の末尾）。後にマージする側が手で解決し、`pyproject.toml` の hash を pin し直す。
- vendored `llm_mem0` は `0.3.2+botquality.7`。新しい設定はすべて既定値付きで、既存の呼び出し側は変わらない。**デプロイ時に vendor パッケージの再インストールが必要**。
