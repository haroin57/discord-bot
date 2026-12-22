# ADR-0079: 短い雑談ターンだけ per-message effort で effort を下げる

## Status: accepted

## Context:
#151 の B5。
- 応答の effort は top-level の `output_config.effort`（`CLAUDE_EFFORT`、既定 medium）で全ターン共通。ターンごとに top-level を変えると messages の cache が無効になるので、変えてはいけない。
- per-message effort（beta `mid-conversation-output-config-2026-07-01`）は、`{"role": "system", "content": [], "output_config": {"effort": X}}` を新しい入力のある user ターンの直後に置くと、その応答から次の marker まで X で動く。marker を後から挿入・移動・削除すると履歴の改変になり、後ろの thinking block が無効になる。そのため、ライブで送った位置とバイト列を replay で必ず再現する必要がある。
- bot の既定モデル `claude-opus-4-8`（refusal fallback 先も同じ）は per-message effort に対応していない（400）。

## Decision:
**判定: `EFFORT_ROUTER_ENABLED`（config、既定 false）**
- `router.route_effort()`（純関数）は、次をすべて満たすときだけ `EFFORT_ROUTER_LOW_EFFORT`（既定 low）を返し、それ以外は None（設定値のまま）を返す。添付なし、本文が `EFFORT_ROUTER_MAX_CHARS`（既定 200）字以下、`route_request(auto_enabled=True)` の score が 0 で judgment なし、`pick_mcp_servers()` が BASE 以外を選ばない、`should_use_memory_llm_mode` が false、`is_investment_query` が false、tier が deliberate でない。
- 判定は `bot_pipeline/model.py` で、Claude provider のときだけ行う。`/effort` の override があるときは router を呼ばない。結果は ContextVar で entry に渡すので、Codex の経路と `call_with_tools` の引数は変わらない。判定したターンごとに INFO を 1 行出す（level・各条件の真偽・文字数だけ）。

**marker**
- ターンが求める level は `/effort` > router > なし。user 行の `effort` に保存する。marker 自体は保存しない（永続化前に expansion から除く）。
- 規則は `effort_markers.next_effort_marker` の 1 つだけ。窓の先頭では「現在値＝設定値」から始め、level があってそれが現在値と違えば marker を置く。level のない行で現在値が設定値と違えば、設定値に戻す marker を置く。replay の walk（`load_api_replay_channel`）はこれを行ごとに適用する。ライブのターンは `ReplayLoad.effort_current` から同じ一歩を進める。`/effort` のターンも保存した level で walk されるので、`/effort` が常に勝つ。
- ライブの marker は、`run_agent_loop` が user ターンを追加した直後に置く。ContextVar `live_effort_marker` 経由で渡し、各リクエストの最初の loop 呼び出しにだけ付ける。署名は互換テストで固定されているので変えない。auto-resume / revision の user ターンには付けない（replay でも付かない）。loop が読んだ時点で消費するので、tool から起動した Agent の subagent にも付かない。`/btw` の side question は、replay が残した level を自分の effort に戻す。
- 送信: `_normalize_history_for_api` は marker をそのまま通す。cache breakpoint は user message にしか付かない。`_build_stream_kwargs_impl` は、marker があり、モデルが対応表（Fable 5.2/5.1、Mythos 5.2/5.1、Opus 5.5、Opus 5、Sonnet 5.5、Haiku 5.5）にあるときだけ marker と beta を送る。それ以外では marker を外すので、Opus 4.8 宛ての request は router なしと同じになる。top-level の effort は変えない。
- fail-safe: marker を含む request が 400 で、本文が `messages.N.output_config: Extra inputs are not permitted`、`output_config.effort requires a model that supports per-turn effort`、または output_config/effort と thinking を併記したエラーのとき、プロセス内で marker を止め（ログは 1 回）、marker なしで 1 回だけ再送する。以後は保存済みの level を無視し、新しい行にも書かない。
- `_sanitize_replay_messages`（expansion に紛れた marker は落ちる）、`_prune_orphan_tool_blocks`、要約による fold、microcompact、stable replay window、`fix_history_integrity` で、marker が自分のターンと一緒に残るか落ちるかをテストで確認した。

## Consequences:
- 既定 env では #153 とバイト単位で同じ。新しいフィールド・marker・beta は出ず、保存済みの `effort` も無視する。
- 既定モデル（Opus 4.8）のまま flag を on にしても、行に `effort` が付くだけで request は変わらない。効くのは対応モデルを使うときだけ。
- on から off に戻すと、replay から marker が消える。最初の marker の位置から prefix が変わるので、cache の作り直しが 1 回起きる。その後ろの thinking block は改変された履歴として扱われる（opus-5-5 は drop_block。他モデルでの扱いは未確認）。
- fail-safe はプロセスが再起動すると解除される。API が拒否し続けるなら、起動ごとに 400 が 1 回出る。止めるには flag を off にする。
- ターン中の compaction（in-loop fold）が起きたターンは、fold 前の状態で marker を決めている。そのため次のリクエストで、その位置だけ作り直しが 1 回余分に起きることがある。
- 未確認（実 API で要確認）: bot の認証経路がこの beta を受け付けるか。`MODEL_BETAS` に既にある `per-turn-control-2026-07-01` が同じ機能の別名かどうか。beta を足したときに cache に影響するか。server-side `fallbacks`（Opus 4.8 宛て）と marker の併用。thinking 無効時のエラー文言（推測）。対応モデル表（文書による）。
- low effort での回答品質は評価していない。flag は opt-in のまま。
- `message_codec.py` / `request_shape.py` / `tool_loop.py` は release gate の tool-loop protected subset に入っている。この PR では protected evidence manifest を再固定していないので、`test_tool_loop_protected_subset_matches_immutable_evidence` はレビュー後に owner が再固定するまで落ちる。
