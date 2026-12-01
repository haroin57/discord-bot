# ADR-0057: Mem0 ingest の毒入り batch 隔離と MCP allow-list の起動経路別設定

## Status: accepted

## Context:
2026-11-25 以降、kanae-prod の Mem0 で2つの障害が同時に起きていた。

1. **MCP allow-list の設定漏れ (#102)**: e6ef81e で `mcp_mem0_server.py` に namespace allow-list（既定は先輩の ID のみ、追加は `MEM0_MCP_ALLOWED_USER_IDS`）が入った。共有 HTTP デーモン（:8013、codex 等が使う、`MCP_HTTP_PORT` 設定時）経由の cross-tenant アクセスを防ぐのが目的だった。ところが bot が自分で起動する stdio インスタンスにはこの環境変数がどこからも渡っておらず、もう一人の admin（b0nchichi）の `search` / `add` がすべて `permission denied` で弾かれていた。戻り値も `permission denied` だけで、モデルからは原因が分からなかった。
2. **ingest の大量失敗と無限 retry (#103)**: 抽出ルールと system prompt は fact / relation ごとの `source_quote` を要求しているのに、出力 JSON テンプレートには `source_quote` が無かった。テンプレートどおりに出力するモデルは言い換えた fact を quote なしで返す。そのため全 item が rejected になり、chunk 全体が `status=error, error=invalid_or_ungrounded_facts` になっていた。さらに `bot_record` は決定的な失敗も一時的な失敗と同じ扱いで、上限付き backoff で永久に retry していた。6 batch が retry_count 最大約725で詰まり、後ろのターン（最大72ターン）を止め、retry のたびに抽出の LLM 呼び出しを消費していた。

## Decision:
**#102 — allow-list を起動経路ごとに分ける**
- bot が起動する stdio インスタンス（`config.MCP_SERVERS_MEMORY["mem0"]["env"]`）には、`ADMIN_USER_IDS` から作った `MEM0_MCP_ALLOWED_USER_IDS`（15〜22桁の snowflake だけ、カンマ区切り）を渡す。環境変数で明示されていればその値を優先する。非 admin は含めない。そもそも restricted（非 admin）のターンには MCP サーバーが1つも渡らない。
- 共有 HTTP デーモンはこの config を使わないので、明示の上書きが無い限り今までどおり先輩の namespace だけに絞る。サーバー側の allow-list の仕組みは変えない。
- 拒否時の戻り値は `permission denied: user_id not in this MCP instance's allow-list (MEM0_MCP_ALLOWED_USER_IDS)` にする。許可 ID の一覧は出さない。WARNING ログは残す。

**#103 — grounding は item 単位、毒入り batch は隔離する**
- 抽出テンプレートの fact と relation の例に `"source_quote":"<user_text の連続した原文>"` を足す。
- quote が無い・本文に quote が無い・`speaker != "self"`・`normalize_fact` で弾かれる item は捨てる。保存しないという保証は今までどおり。rejected があれば retry するのも同じ。ただし最後の attempt のあとは、見つかった grounded な fact（0件でもよい）と `rejected` 件数を付けて `status=ok` を返し、WARNING を出す。schema が壊れた出力・truncation・transport エラーは今までどおり error にする。
- `bot_record` は失敗を2種類に分ける。`invalid_or_ungrounded_facts` / `invalid_extraction_schema` / `truncated_extraction` / `input_exceeds_chunk_budget` / `invalid_pre_extracted_facts` / `request_id_required_for_long_input` / `completed_job_target_missing` のいずれかを含むもの（`;` で連結された場合は1つでも含めば）と、`retryable=False` のものは**決定的**、それ以外は**一時的**とする。
- 決定的な失敗が `MEM0_BATCH_MAX_DETERMINISTIC_FAILURES`（既定5）回に達するか、種類を問わず失敗が `MEM0_BATCH_MAX_RETRIES`（既定100）回に達したら、batch を `mem0_batch_deadletter/<channel>.jsonl` に移し、ERROR ログを出す（channel / batch_id / user_id / reason / kind / retry_count）。上限未満なら今の backoff のまま retry する。continuation（進捗あり）はカウントをリセットするので dead-letter にならない。
- dead-letter の書き込みは vendored `llm_mem0.batch.deadletter_batch()` に置く。旧ランタイムが残した既存の jsonl と同じ形式（batch_id / user_id / error / parked_at / turns）に channel_id / kind / retry_count / deterministic_failures を足したレコードを追記して fsync し、そのあとで inflight から外す。lease を持っていない呼び出しは何もしない。batch 内の request key は completed に入れて、同じメッセージが再配送されても毒入り batch が復活しないようにする。

## Consequences:
- b0nchichi の namespace に MCP から再び読み書きできるようになる。共有デーモンの制限は変わらない。運用で `MEM0_MCP_ALLOWED_USER_IDS` を明示している環境は、その値がそのまま使われる。
- テンプレートどおりに出力するモデルでも quote が付くようになる。それでも付かない item は捨てられ、batch は ok として ack される。言い換えだけの fact は失われるが、grounding の無い記憶を入れないという方針どおりの結果。
- 毒入り batch は最大5回（決定的）／100回（その他）の試行で隔離され、後ろのターンが止まらなくなる。LLM 呼び出しの浪費も上限で止まる。dead-letter に入れたものは自動では再処理しない。流し直しは運用で明示的に行う。redrive するときは、completed に入った request key により同じ message_id の `append_turn` が無視されることに注意する。
- 修正前から詰まっていた batch（retry_count が100以上）は、次の試行で成功すれば ack され、失敗すれば上限に達しているのですぐ dead-letter に移る。
- vendored `llm_mem0`（yui と共有）への変更は後方互換。`BatchLease` に足したフィールドは既定値付き、`retry_batch` の新しい引数も既定値付きで、`deadletter_batch` は新規関数。パッケージのバージョンは `0.3.2+botquality.4`。
