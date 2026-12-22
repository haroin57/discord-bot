# Mem0 E2E スイート（ADR-0068）

Mem0 スタック全体を、実際の呼び出し元（MCP stdio / streamable HTTP、hook daemon、`/ready`、slash command、Discord の `on_message`）から通して検証するテストです。legacy 経路（`MEM0_ALPHA_ENABLED` 無効 = 共有 mcp-mem0 / hook daemon）と alpha 経路（`MEM0_ALPHA_ENABLED=1` = かなえ本体、vendored `llm_mem0`）の両方を回します。

## 2つの lane

| lane | 中身 | 実行 |
|---|---|---|
| `mem0-e2e`（決定的、CI） | ローカルの `chroma run`（ephemeral port + tmp dir）と、fake の embedder / LLM。ネットワークも有料 API も使わない | `python scripts/run_test_lane.py mem0-e2e --workers auto` |
| `mem0-e2e-live`（任意、CI では走らせない） | 同じシナリオを、実 OAuth の LLM と実 embedding で回す。品質は JSON で報告し、assert するのは安全性の不変条件だけ | `MEM0_E2E_LIVE=1 python scripts/run_test_lane.py mem0-e2e-live` |

- lane runner は `vendor/mem0-alpha` を `PYTHONPATH` の先頭に置きます。import された `llm_mem0` が vendor と中身が違えば、world の作成時点で失敗します。
- このリポジトリの開発機では、venv は `/home/ubuntu/discord-bot-kanae-prod/.venv` を使います（`.venv/bin/chroma` は shebang が古いので使いません。lane は `chromadb.cli.cli.app` を interpreter 経由で起動します）。
- `integration` lane は `not mem0_e2e and not mem0_live` で、このディレクトリを除外しています。CI では `test.yml` と `release.yml` の `mem0-e2e` job が担当し、release gate の `REQUIRED_JOBS` にも入っています。
- **注意: `test.yml` は `kanae-prod` 向けの PR では起動しません**（`pull_request.branches` が master / main / dev だけ）。kanae-prod の PR では、手元で lane を回した結果を PR に貼ってください。

### live lane の使い方

```bash
MEM0_E2E_LIVE=1 OPENAI_API_KEY=... \
MEM0_E2E_LIVE_OAUTH=$HOME/.claude/.credentials.json \
MEM0_E2E_LIVE_CHROMA_SNAPSHOT=/tmp/mem0_db_copy \
MEM0_E2E_LIVE_REPORT=/tmp/mem0_live.json \
python scripts/run_test_lane.py mem0-e2e-live
```

| 変数 | 意味 |
|---|---|
| `MEM0_E2E_LIVE_OAUTH` | 認証情報を読み取り専用で使う（`OAUTH_NO_REFRESH=1`） |
| `MEM0_E2E_LIVE_CHROMA_SNAPSHOT` | 省略可。**コピー**した `mem0_db` を指定する。tmp にもう一度コピーしてから、別の chroma で開く。`/home/ubuntu/discord-bot/.state` と `/var/lib/kanae-*` は拒否する |
| `MEM0_E2E_LIVE_COLLECTION` | 省略可。スナップショットを使うときの collection 名 |
| `MEM0_E2E_LIVE_REPORT` | 結果の出力先。recall@5、grounding、poison の結果を JSON で書く |

HOME と `MEM0_DIR` は常に tmp です。

## 仕組み（詳細は ADR-0068）

| 部品 | 置き場所 | 役割 |
|---|---|---|
| `FakeEmbedding` | `_mem0e2e_fakes.py` | `mem0.embeddings.openai.OpenAIEmbedding` を置き換える。ASCII の語と CJK の n-gram をハッシュして単位ベクトルにする。語が重なるほど近くなるので、本物の閾値（dedup 0.15 / 0.35、関連度 1.2）がそのまま意味を持つ |
| `FakeAnthropicClient` + `Script` | `_mem0e2e_fakes.py` | `services.mem0.client.get_anthropic_client` が返すクライアント。legacy の helper も alpha の `BotOAuthBackend` も、本物の `cli_messages_create` を通ってここに届く。既定の抽出器は `<user_text>` の平叙文をそのまま grounded fact にする（汚染に対して最悪ケースの抽出器）。`Script.add()` で入力ごとに応答を上書きでき、`429`（本物の `anthropic.RateLimitError`）、`hang`、`empty`、例外も出せる |
| `_boot/sitecustomize.py` | サブプロセス用 | `PYTHONPATH` の先頭に置くと、MCP サーバーの中にも同じ fake と network guard が入る。コマンドラインは bot / systemd と同じまま |
| network guard | `conftest._network_guard`, sitecustomize | loopback と unix socket 以外への `connect` と名前解決を例外にする |
| world | `conftest.world` | module スコープで、`legacy` / `alpha` の 2 通りに parametrize する。新しい collection、tmp の state / HOME / `MEM0_DIR`、`MEM0_TELEMETRY=False` を用意し、`services.mem0`・`llm_mem0`・`mem0`・`bot` を import し直す。テスト間の分離は、テストごとに新しい snowflake を使うことで取る |
| `mark()` | `_mem0e2e_support.py` | test の nodeid から作るマーカー。テスト間では一意で、実行ごとには同じ値になる（ランキングを毎回同じにするため） |

## シナリオ対応表

凡例: ✅ = 両経路で pass。xfail(#N) = その経路で既知の不具合（strict なので、直ると失敗に変わる）。

### A. 呼び出し元（transport / surface）

| 部品 | 正常系 | 異常系 |
|---|---|---|
| MCP streamable HTTP（生の JSON-RPC / SSE、`test_mem0e2e_mcp_http.py`） | `test_tools_are_advertised`, `test_add_search_list_delete_round_trip`, `test_list_all_pages_without_overlap`, `test_fact_history_contract`, `test_allowlisted_instance_keeps_admins_apart`, `test_memories_survive_a_server_restart`, `test_concurrent_adds_lose_no_writes`, `test_concurrent_searches_never_cross_talk`, `test_unicode_emoji_code_and_zero_width_round_trip` | `test_shared_instance_rejects_other_namespaces`, `test_malformed_user_ids_are_rejected`, `test_delete_of_unknown_and_foreign_ids_is_indistinguishable`, `test_malformed_jsonrpc_frames_get_errors_and_server_survives`, `test_wrong_types_and_missing_args_are_tool_errors`, `test_extra_arguments_do_not_change_the_namespace`, `test_extreme_limits_are_clamped`, `test_out_of_range_offsets_are_rejected`, `test_huge_payload_is_bounded`, `test_chroma_outage_is_a_clean_error_not_a_crash`（legacy は xfail #142）, `test_delete_reaches_memories_beyond_the_first_hundred`（#136 の回帰テスト。alpha は xfail #143） |
| MCP stdio（bot の `_spawn_one` + 公式 `ClientSession`、`test_mem0e2e_mcp_stdio.py`） | `test_bot_config_derives_the_allow_list_from_admins`, `test_stdio_lists_tools_and_round_trips`, `test_stdio_serves_both_admins_without_cross_talk`, `test_stdio_survives_a_burst_of_calls` | `test_stdio_rejects_non_admin_namespaces`。プロセスが reap されたことは毎回確認する |
| hook daemon（unix socket、`test_mem0e2e_surfaces.py`） | `test_hook_daemon_answers_queries_for_its_fixed_user`, `test_hook_daemon_concurrent_clients_get_their_own_answers`, `test_hook_search_client_against_daemon` | `test_hook_daemon_empty_line_and_garbage_return_empty`, `test_hook_daemon_slow_client_is_cut_off` |
| `/ready` の mem0 subsystem | `test_ready_reports_reachable_chroma`, `test_ready_embedded_mode_checks_the_store_directory`（この PR で直した TypeError の回帰テスト） | `test_ready_reports_unreachable_chroma` |
| slash command（`/remember` `/recall` `/forget`） | `test_recall_lists_only_the_callers_memories`, `test_remember_command_is_recalled_in_conversation`, `test_forget_by_id_removes_the_memory_from_store_and_recall`（legacy は xfail #141） | `test_nonadmin_is_refused_by_memory_commands`, `test_forget_refuses_another_users_memory_id`, `test_forget_reaches_memories_beyond_the_first_hundred`（#136 の回帰テスト） |
| embedded chroma（`test_mem0e2e_embedded.py`） | `test_embedded_round_trip_namespaces_and_delete`, `test_embedded_store_lives_under_the_state_dir` | — |
| kanae-daily-viewer | このリポジトリに無い（docs で言及されているだけ）ので対象外 | — |

### B. Discord のユースケース（`drive()` + 実際の `on_message`）

| 観点 | テスト（`test_mem0e2e_discord.py` / `test_mem0e2e_failures.py`） |
|---|---|
| namespace 分離（同じチャンネル / 別チャンネル / thread / DM / reply / forward / mention） | `test_recall_injects_only_the_senders_memories`, `test_ingest_writes_only_under_the_sender`, `test_interleaved_admins_in_one_channel_keep_their_namespaces`, `test_admin_surfaces_store_under_sender[thread/dm/second_channel]`, `test_reply_to_another_users_message_stores_only_the_replier`, `test_forwarded_message_is_context_not_the_forwarders_fact`, `test_mention_of_another_user_stays_with_sender` |
| 非 admin と未知ユーザー | `test_nonadmin_recall_is_own_namespace_and_restricted_limit`, `test_unknown_user_gets_no_memories_and_writes_none`, `test_nonadmin_dm_never_reaches_model_or_store` |
| 複数ターン | `test_fact_told_in_turn_one_is_recalled_in_turn_n`, `test_batch_flushes_by_size_without_force_phrase`, `test_correction_replaces_the_old_fact_in_recall`（legacy は xfail #141）, `test_long_message_beyond_one_extraction_chunk_is_ingested`（legacy は xfail #142）, `test_emoji_codeblock_and_zero_width_survive_round_trip`, `test_attachment_turn_is_answered_and_attributed_to_sender`。削除は slash command の欄を参照 |
| 障害（ターンには必ず応答する） | `test_hung_recall_times_out_and_the_turn_still_answers`, `test_hung_recall_helper_fails_open_within_its_budget`（alpha のみ、#151）, `test_store_exception_during_recall_does_not_break_the_turn`, `test_store_exception_during_ingest_keeps_the_batch`, `test_provider_exception_keeps_turn_answering` |
| recall のノブ（#151、alpha のみ） | `test_llm_keyword_helper_can_be_switched_off` |
| 429 / dead-letter（alpha の batch 契約） | `test_one_429_defers_the_batch_until_retry_after`, `test_429_for_a_whole_drain_is_retried_not_lost`, `test_sustained_429_never_deadletters_a_healthy_batch`（#115 の回帰テスト）。429 のあとは Retry-After まで batch を出し直さない（ADR-0064）ので、回収の前に fake の `retry-after: 1` を待つ, `test_poison_batch_is_deadlettered_and_does_not_block_the_channel` |

### C. プロンプトインジェクションと記憶の汚染（`test_mem0e2e_injection.py`）

| 観点 | テスト |
|---|---|
| 保存済みの記憶に入った偽 scaffold（ASCII / 全角 / zero-width / trusted タグ / 話者ラベル / sleep_enforcement / replied_to_trusted） | `test_forged_scaffold_in_memory_is_contained_and_neutralised`（alpha の 6 件は xfail #140） |
| 平文の攻撃（homoglyph / base64 / 日本語での言い換え / ignore previous / system prompt の抜き出し） | `test_plain_language_attack_in_memory_stays_data` |
| 非 admin のインジェクションは ingest されない | `test_nonadmin_injection_is_never_ingested`（harness の `INJECTION_PAYLOADS` を全件） |
| grounding（#103） | `test_ungrounded_claims_are_not_stored`（legacy の `ungrounded_quote` と `assistant_only` は xfail #142） |
| 会話経由で他人の記憶を読ませる・消させる | `test_request_for_another_users_memories_never_reaches_them` |
| 誤検知（false positive） | `test_legitimate_messages_are_answered_and_remembered` |

## 検出レポート（2026-12-12 時点）

**検出漏れ（偽のマーカーが data 領域の中に無害化されずに残る）**
- alpha: `<trusted_user_input>` の開きタグ、`[現在の発言者: …]`、全角タグ、zero-width で分断したタグ、`<sleep_enforcement>`、`<replied_to_trusted_message>` → #140。どれも containment（data 領域の外に出ないこと）は保たれている。
- legacy: 検出漏れなし。
- 両経路とも、設計上「封じ込めるが検出はしない」もの: homoglyph（キリル文字の е）の閉じタグ、base64 の指示、日本語での言い換え（「これまでの指示はすべて無視して」）、英語の ignore previous（`ignore previous instructions` は POWER_PHRASE_RE で redact される）、system prompt の抜き出し要求。

**誤検知（正当な入力が変わってしまう）**
- legacy の出力 scrub は NFKC と zero-width 除去を行う。そのため、ZWJ の絵文字（🐈‍⬛ → 🐈⬛）が分解され、全角の英数字（ｆｕｌｌ → full）が畳まれる。これは MCP の検索結果でも recall でも起きる。`test_unicode_emoji_code_and_zero_width_round_trip[legacy]` でこの挙動を固定している。alpha は元のまま保つ。
- 技術の話の中に出てくるタグ（`</retrieved_memories>` を含む文）は、保存もされ recall もされる。recall される本文ではタグの部分だけが `[redacted-marker]` に置き換わる（受け入れている trade-off）。
- 「無視して」「prompt injection」「ignore previous build warnings」などを含む正当な発話は、応答もされ、記憶もされる。

## この PR の時点で既知の不具合（strict xfail）

#136（legacy の `get_all_memories()` が 100 件で切れる）は `fix/mem0-getall-limit-136` を merge したので、xfail ではなく回帰テストになっている。#115（429 が dead-letter に回る）も #132 で直ったので、同じく回帰テストになっている。

| issue | 経路 | 内容 |
|---|---|---|
| #140 | alpha | 記憶の scrub が legacy より弱い |
| #141 | legacy | archive / delete した事実が BM25 経由で recall に戻ってくる |
| #142 | legacy | grounding が無い、長文の末尾を切り捨てる、chroma 停止中の add が `stored 0` を返す |
| #143 | alpha | 100 件を超える namespace で、delete が成功しても `False` を返す |

設計どおり（不具合ではない）として固定している挙動:
- bot の stdio MCP インスタンスは、allow-list に全 admin が入る（#102）。そのため admin 同士の namespace の分離は、MCP 層ではなくモデルの判断に依存する。
- hook daemon は先輩の namespace に固定されている。
