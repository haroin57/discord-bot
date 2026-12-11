# ADR-0062: Mem0 の provider エラーを fail-open で握りつぶさず transient として伝える

## Status: accepted

## Context:
issue #115。`BotOAuthBackend.complete`（`services/mem0/auth_backend.py`）は provider の全例外を捕まえて `""` を返していた。抽出（`llm_mem0.extract.extract_full_signals`）は `json.loads("")` の失敗を「途中で切れた JSON」とみなして `truncated_extraction` を付ける。ADR-0057（#103）からは `truncated_extraction` が**決定的な失敗**なので、429 が 5 回続くだけで正常な batch が dead-letter に回り、記憶が保存されずに消える。

2026-11-29 には 429 の burst（約 2 時間で 112 件）のあいだに `truncated_extraction` の retry が 56 件出ていた。このときは #104 のデプロイ前だったので retry で済んだが、現行コードなら dead-letter になる。

さらに、foreground の drain（`_record_alpha_turn`）は backoff の base が 0 なので、429 でも次のターンですぐ retry して rate limit をさらに消費していた。

`llm_mem0.llm.complete_text` の docstring は「Provider/timeout failures propagate to the stage owning its retry policy」と定めていた。一方で `AuthBackend.complete` の docstring は「Returns "" on any failure」で、この二つの契約が食い違っていた。

## Decision:
1. **backend は失敗を送出する。** `AuthBackend.complete` の契約を「provider エラーは raise。`""` は provider が本当にテキストを返さなかったときだけ」に改める。`BotOAuthBackend.complete` は try/except をやめ、SDK の例外（`anthropic.RateLimitError` 等）をそのまま送出する。LLM クライアントがまったく無いときは `Mem0LLMUnavailableError` を送出する。`CancelledError` は `BaseException` なので触らない。
2. **fail-open は失敗しても安全な呼び出し側だけが持つ。** `complete()` を直接呼ぶのは `llm.complete_text` だけで、その呼び出し元は次の 2 つ:
   - `extract.extract_full_signals`（記憶の書き込み）: 例外を `extract_transport:<例外型>` として返す。これは deterministic の集合に入らないので transient になる。
   - `llm.complete_json`（分類・dedup 判定・merge・conflict 判定・schema 抽象化・検索の keyword / HyDE / rewrite / rerank）: もともと例外を捕まえて `None` を返す fail-open。各呼び出し元の `None` の扱いはすべて安全側（メタデータ無し、"different" で両方残す、conflict は `retryable=True` で batch を transient retry、検索は元のクエリ・元の順位）。
3. **空の completion は `empty_completion`（transient）にする。** `raw == ""`（fence を剥がした後も含む）は `truncated_extraction` と区別する。fail-open のまま残っている backend（yui が使う vendored の `api_key` / `anthropic_cli`）や、thinking だけで出力を使い切った応答もこちらに入る。本当に途中で切れた JSON は今までどおり `truncated_extraction`（決定的）。
4. **429 では Retry-After を尊重する。** `llm.retry_after_hint(exc)` が `retry-after-ms` / `retry-after`（秒または HTTP-date）を読む。ヘッダーの無い 429 は 30 秒、上限は 1 時間。抽出は Retry-After のある失敗ではその chunk の再試行をやめ、`retry_after` 秒を結果に載せる（chunk 間では最大値）。`ingest` はそれを add の結果に通す。`bot_record` は `retry_batch(min_delay_seconds=...)` で backoff の下限にする（`retry_max_seconds` で頭打ち）。値が無いときは今までと同じ引数で `retry_batch` を呼ぶ。

## Consequences:
- 429・timeout・認証切れで batch が dead-letter に回らなくなる。transient なので、上限は `MEM0_BATCH_MAX_RETRIES`（既定 100）だけになる。
- 空の completion が毎回続く入力（例: thinking 付きモデルが常に出力を使い切る設定ミス）は、決定的な上限 5 回ではなく上限 100 回まで retry する。LLM 呼び出しの浪費はこの上限と backoff で抑える。設定ミスは retry ログの `empty_completion` で見分けられる。
- foreground の drain も 429 のあとは Retry-After まで batch を claim しない。その間の新しいターンは batch に溜まるだけで失われない。
- vendored `llm_mem0` の変更はすべて後方互換（新しい引数は既定値付き、新しい結果キー `retry_after` は追加のみ）。バージョンは `0.3.2+botquality.5`。**デプロイ時に vendor パッケージの再インストールが必要**（#121 の drift 問題そのもの）。古い `llm_mem0` が残っていても、bot 側は Retry-After が無い限り旧シグネチャで `retry_batch` を呼ぶので TypeError にはならない。ただし Retry-After 付きの 429 では `min_delay_seconds` を知らない旧 `retry_batch` が TypeError になり、retry の永続化に失敗する（lease が切れれば自動で回復する）。
- `complete_json` は例外を型名だけでログに出す。以前 backend が出していた `Error code: 429 - ...` の本文は出なくなるが、型名（`RateLimitError`）で原因は分かる。
