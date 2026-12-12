# ADR-0067: legacy Mem0 の全件取得で limit を必ず渡す／MCP delete の所有権を id で引いて確認する

## Status: accepted

## Context:
#135 の E2E 検証で、共有の mcp-mem0（alpha OFF）で新しく add した記憶を `delete` すると `permission denied` が返ることが分かった（#136）。

- mem0ai 1.0.11 の `Memory.get_all` は既定値が `limit=100`。legacy の `services/mem0/client.py` の `get_all_memories(user_id, limit=None)` は、`limit is not None` のときしか `limit` を渡していなかった。そのため「全件」のつもりの呼び出しが、黙って先頭 100 件に打ち切られていた。
- MCP の `delete` は、namespace を全件 list して memory_id が含まれるかで所有権を確認していた。101 件目以降の記憶は「存在しない」と判定され、拒否されていた。
- 同じ打ち切りは、legacy の decay（tier 再計算・gist）、replay（schema 抽出）、core memory の候補取得、`/memory` 系コマンドにも及んでいた。`MEM0_ALPHA_ENABLED=1` のかなえ本体は、vendor の `llm_mem0.client.mem_get_all` が `limit=None` を明示しているため、影響を受けていなかった。
- `services/mem0/integrity.py` の canonical 移行カバレッジ（`_ensure_canonical_ready`）と `backfill_legacy(limit=None)` も、`mem.get_all` に limit を渡しておらず、同じく 100 件で切れていた。

## Decision:
1. **legacy `get_all_memories` は `limit` を常に渡す。** vendor の `mem_get_all` と同じ契約にする。`None` は上限なし（Chroma は `None` を受け付ける）。正の int 以外は `ValueError`（strict なら送出、非 strict なら警告して `[]`）。filters-style のフォールバックは legacy に無いので移植しない。
2. **全件スキャンは件数と所要時間をログに出す。** `get_all_memories` で `limit=None` のときに、`Mem0 get_all full scan: user=… rows=… elapsed_ms=…` を INFO で出す。`stacklevel=2` で、レコードの関数名・行番号は呼び出し元（decay / replay / core memory など）になる。ページングは今は入れない。alpha 経路はすでに同じ全件取得で動いているので、まずは実測を見る。
3. **MCP `delete` の所有権は、id で 1 件だけ引いて確認する。** `delete_memory` と同じストア（legacy は `services.mem0.client`、alpha では `llm_mem0.client`）の `_get_mem0()` から `mem.get(memory_id)` を呼び、返ってきたレコードの `user_id` が allow-list で認可済みの namespace と一致するときだけ削除する。namespace の件数に依存しない。
   - 存在しない id と、別の namespace の id は、どちらも同じ `permission denied` を返す（id が存在するかを外に漏らさない）。
   - mem0 の Chroma アダプタは存在しない id に対して `IndexError` を投げるので、これを「存在しない」として扱う。それ以外の例外とストア不在は、従来どおり `(mem0 delete failed: store unavailable; ownership could not be verified)` で fail closed にする。
4. **integrity の全件スキャンも `limit=None` を明示する。** canonical 移行カバレッジと `backfill_legacy` が、1 ページ目より後ろの provider 行を見落とさないようにする。

## Consequences:
- 共有 mcp-mem0 で、101 件目以降の記憶も本人の namespace なら削除できる。別の namespace の id を拒否する挙動は変わらず、テストで固定した。
- legacy の decay / replay / core memory は namespace 全体を見るようになる。先輩の namespace（数千件）では 1 回あたりの取得量が増える。core memory は TTL キャッシュ（`MEM0_CORE_CACHE_TTL_S`、既定 300 秒）の内側なので、増えるのはキャッシュミス時だけ。alpha のかなえ本体は以前からこのコストを払っている。ログで実測し、重ければページングを検討する。
- これまで 100 件しか処理されていなかった decay / gist が、残りの記憶にも初めてかかる。alpha OFF の定期ジョブが実際に動いていた場合、修正後の最初の実行で tier の遷移がまとまって起きる可能性がある。`dry_run` で遷移数を確認してから適用するのが安全。
- `bot_commands/memory.py` の `_ensure_owned` は、台帳に無い id を探すときに今も namespace を全件 list する。結果は正しくなったが O(namespace) のまま。by-id に寄せるのは follow-up とする。
- vendor の standalone `mem0-alpha-mcp`（`llm_mem0.mcp_server.delete_memory`）は、namespace の所有権を確認せずに id だけで削除する。このリポジトリはこれをデプロイしていないので、vendor はこの PR では変えず、#137 で扱う。
