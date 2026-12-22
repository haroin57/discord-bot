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
3. **B2 helper ごとの予算（既定 8 秒）**: recall の 4 呼び出し（rewrite / HyDE / keywords / rerank）だけ `MEM0_RECALL_HELPER_TIMEOUT_S` を期限にする。0 以下・不正値・600 超は `MEM0_HELPER_TIMEOUT_S` を継承する。`MEM0_HELPER_TIMEOUT_S` 自体は下げない（抽出は正当に長い）。2 段（3 本の並列 → rerank）× 8 秒 + 検索など約 3 秒 < 20 秒なので、遅い helper は recall の期限内に fail-open する。
4. **C7 recall 専用 executor（既定 8 スレッド）**: `search_memories_smart` の中で呼ばれた fan-out のスレッド処理を `mem0-recall-*` の専用プールで動かす。ContextVar は `asyncio.to_thread` と同じく引き継ぐ。`search_memories` は ingest の dedup 検索とも共用なので、プールの切り替えは「smart recall の中か」を ContextVar で判定し、書き込み経路と core の `get_all` は既定 executor のまま残す。`MEM0_RECALL_THREADS` は初回に 1 度だけ読む。0 で `asyncio.to_thread` に戻る。
5. **C8 sub-query の上限（既定 0 = 上限なし）**: `MEM0_QUERY_VARIANTS_MAX` > 0 のとき、元クエリ > morpho > HyDE > keywords > rewrite > alias の順に残し、残ったものは元の順序のまま使う。単純な先頭切りだと alias が先に並ぶので HyDE・keywords から落ちる。
6. **B1 LLM 段を減らすノブ（すべて既定は現状維持）**: `MEM0_CHEAP_FIRST_SPECULATIVE`（cheap-first の判定と並行して 3 本を先に始め、確信ありなら取り消し、escalate ならその結果を使う）、`MEM0_CHEAP_FIRST_KEEP_RERANK`（確信ありの経路でも rerank する）、`MEM0_LLM_KEYWORDS_ENABLED`、`MEM0_RERANK_MAX_CANDIDATES` / `MEM0_RERANK_SNIPPET_CHARS`（rerank に渡す候補数と 1 候補の文字数）、bot 側の `MEM0_ADMIN_FORCE_LLM_MODE`（admin の毎ターン rewrite+rerank）。
7. **C6 書き込みと recall の競合は計測だけ**: core キャッシュの無効化・再取得の挙動は変えない。`core=` と `core_ms` で頻度と待ち時間を見る。スレッドプールの競合は C7 で緩和する。

## Consequences:
- 既定値で挙動が変わるのは A6（embedding の開始が早まるだけで結果は同じ）、B2、C7。品質に効く B1・C8 は既定 OFF で、評価してから切り替える。
- B2 の副作用: rerank が予算切れで fail-open すると、ベクトル順の上位 `top_k` を距離ゲート無しで返す（rerank 経路はもともと距離ゲートを持たない）。予算が短すぎると、遅いが正常な helper まで捨てることになる。`[MEM0_RECALL_TIMING]` の `*_ms` で 8 秒に近い値が出るかを見る。
- A6 は rewrite ありの recall で embedding の HTTP を 1 本増やす場合がある（既知分と LLM 分の 2 回）。総量は同じで、C8 の上限で後から落ちる variant も先に embedding される。
- C7 は recall ごとに最大 8 本のスレッドを専用に持つ。プロセス全体のスレッド数はその分増える。
- recall 中は ingest の dedup 検索と別のプールになるので、書き込みが多いときでも recall がキューで待たない。ただし Chroma と sqlite 自体の競合は残る。
- vendored `llm_mem0` は `0.3.2+botquality.7`。新しい設定はすべて既定値付きで、既存の呼び出し側は変わらない。**デプロイ時に vendor パッケージの再インストールが必要**。
