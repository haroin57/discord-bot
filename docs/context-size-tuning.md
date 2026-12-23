# 文脈サイズの調整（約 100k トークン運用）

#151 B6 / ADR-0078。replay する文脈を約 100k トークンに抑えるための env の組み合わせ。
既定値（1M 窓の近くまで溜めてから要約する）は変えていない。以下はすべて opt-in。
**小さい文脈での回答品質は評価していない。**

## 値の組み合わせ（一式で変える）

| env | 既定 | 約 100k 用 | 意味 |
|---|---|---|---|
| `CONTEXT_1M_ENABLED` | 1 | 1（変えない） | 窓は 1M のまま。beta ヘッダーも変わらないので cache 全体の作り直しは起きない |
| `HISTORY_COMPACT_PCT_OVERRIDE` | 0 | 10 | 境界 compaction のトークンしきい値 = 1M × 10% = 100k |
| `HISTORY_COMPACT_TRIGGER_CHARS` | 240000 | 60000 | **上と一緒に下げる**（落とし穴 2） |
| `PROACTIVE_COMPACT_HARD_PCT` | 未設定 | 30 | ターン中の fold を 300k にする（落とし穴 1） |
| `MAX_MESSAGES_PER_CHANNEL` | 125 | 60 | replay の窓 = 120 行（60 ターン） |
| `COMPACT_HISTORY_TOOL_RESULT_CHARS` | 4000 | 2000 | 保存する tool_result 1 件あたりの上限（新しく書く行だけに効く） |
| `CLAUDE_API_REPLAY_EXTRA_ROWS` | 0 | 20 | stable replay window。窓が飽和すると先頭行が毎ターン変わって prefix が作り直されるので、それを防ぐ |
| `MICROCOMPACT_STICKY` | 0 | 1 | microcompact の決定を warm な間は固定する |
| `MICROCOMPACT_ON_REANCHOR` | 0 | 1 | 窓が re-anchor したときに、古い `COMPACTABLE_TOOLS` の結果を落とす（STICKY と EXTRA_ROWS が前提） |
| `HISTORY_MAX_AGE_DAYS` / `MICROCOMPACT_GAP_MIN` / `MICROCOMPACT_KEEP_RECENT` | 15 / 60 / 5 | 変えない | |

トークン数は、system・tools・replay を含めたリクエスト全体で数える（`last_context_tokens`）。
固定部分（system prompt と tool 定義）が先に場所を取るので、履歴に使えるのは 100k より少ない。
固定部分の大きさは、再起動後の最初のターンの usage ログで確かめる。

## 落とし穴 1: ターン中の fold が一緒に下がる
`proactive_hard_threshold_tokens()` は、`PROACTIVE_COMPACT_HARD_PCT` が env に**無い**場合、境界のしきい値に委譲する。
`HISTORY_COMPACT_PCT_OVERRIDE=10` だけを入れると、tool を多く使うターンが 100k を超えた時点で、応答を止める要約（1〜2 分）がターンの途中で走る。
`PROACTIVE_COMPACT_HARD_PCT` を明示すると、ターン中のしきい値は `窓 × pct` になり、境界のしきい値から切り離される。
大きくすると、途中で止まる回数が減る代わりに、tool の反復ごとに送るトークンが増える。
使える値は (0, 100] の数。それ以外（`inf`・`nan`・範囲外・数値でない値）は未設定と同じ扱いになる。境界のしきい値より低くなる値は使えるが、WARNING が 1 回出る。

## 落とし穴 2: 文字数のゲートが compaction を止める
境界 compaction は「前のターンのトークン数がしきい値を超えている」かつ「replay の文字数が `HISTORY_COMPACT_TRIGGER_CHARS` を超えている」ときだけ動く。
後者は、要約が入った直後に古い usage で再要約するのを防ぐためのゲート。
240000 のままトークンしきい値だけを 100k に下げると、100k トークンの replay（日本語なら 10 万字台）がゲートを越えない。
その結果、`boundary compaction skipped: token gate is stale` が毎ターン出るだけで、compaction は動かない。
ゲートは「100k トークンの replay の文字数」より下で、かつ「要約直後の replay（要約 3〜4k 字 + verbatim の末尾）」より上に置く。60000 はその間に入る。

## 窓の被覆 compaction（ADR-0070）との関係
`MAX_MESSAGES_PER_CHANNEL` を下げると、`WindowCoverage.compaction_plan` が要約を起動する間隔も短くなる。
要約の後に残る verbatim の末尾は既定（`HISTORY_COMPACT_KEEP_CHARS=0`）で約 2 行なので、次に要約を起動するまでに追記できる行数は、およそ `窓の行数 − 3 − HISTORY_WINDOW_COMPACT_MARGIN_ROWS(20)`。
60 なら約 97 行（約 49 ターン）ごと、既定の 125 なら約 227 行ごとに、要約（`HISTORY_COMPACT_MODEL`）を 1 回呼ぶ。
窓の行数が `MARGIN_ROWS + 3` 以下になる値（`MAX_MESSAGES_PER_CHANNEL` ≤ 11）にすると、毎ターン要約を起動してしまう。
窓を小さくするときは、`HISTORY_WINDOW_COMPACT_MARGIN_ROWS` も比例して下げる。

## C3（`HISTORY_PERSIST_SENT_USER_TURN`）と併用するとき
送った user ターンをそのまま残すと、ターンごとの Mem0 / state / shared context のブロックも replay に残る（guild context だけで最大 24,000 字）。
これは文脈を縮める方向と逆に働く。
有効にする前に、`[PROMPT_BREAKDOWN ...] persist_user_turn: sent_chars=… raw_chars=…` のログで、1 行あたりの増分（`sent_chars − raw_chars`）を測っておく。

**前提: `CLAUDE_API_REPLAY_EXTRA_BYTES` を上げてから有効にする。**
stable replay window の余分な先頭行は `max_extra_bytes=100_000` に収まる分しか残らない。
`sent_content` の行はすぐこれを超えるので、窓は最小の tail に戻り、毎ターン re-anchor する（prefix が毎ターン作り直される。C3 の狙いと逆）。
`MICROCOMPACT_ON_REANCHOR=1` なら、そのたびに microcompact も走る。
上限を env で変える `CLAUDE_API_REPLAY_EXTRA_BYTES` は兄弟 PR `perf/151-small-fixes` で入る。その PR が入るまで C3 は有効にしない。

- `COMPACT_HISTORY_SENT_USER_CHARS` は文字数の上限。超えたターンは従来の形で保存されるので、cache の挙動はターンごとに 2 通りに分かれる。
- C3 で安定するのは user ターンだけ。tool_result 本文は `COMPACT_HISTORY_TOOL_RESULT_CHARS` で切って保存され、breakpoint は tool ターンでは tool_result の message に付く。効果が出るのは、tool を使わないか結果が小さいターン。ターンごとの `cache_read` で確かめる。
- 保存したターンを replay から外すときは `HISTORY_REPLAY_SENT_USER_TURN=0`（cache の作り直し 1 回）。書き込みの flag を off にするだけでは、保存済みの行は replay され続ける。
- 送ったとおりに replay するのは、そのターンの発言者自身の行だけ（行の `author_id` で判定）。他の話者の行と `author_id` の無い行は従来の形になる。
  複数の話者がいる channel では、話者が替わるたびに replay のバイト列が変わり、cache の作り直しが 1 回起きる。効果が出るのは主に話者が 1 人の channel。
- `conversation_policy.filter_rows` の所有者・audience による除外は、本番では今は何もしない（`current_conversation` が設定されないため）。所有者の判定は replay の読み込み側でしている。
- sleep enforcement や post-compaction の recovery directive を含むターンは保存しない（従来の形）。
