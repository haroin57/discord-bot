# ADR-0078: replay の user ターンを送信時のバイト列で残す／文脈を約 100k に縮めるための調整口

## Status: accepted

## Context:
#151 の C3 と B6。
- **C3**: API に送る user ターンは `user_content_for_loop`（prompt 全体。plan block・再注入した snapshot・recovery directive が先頭に付くことがある）。JSONL に残すのは `_compact_text(raw_user_text, 2000)` と `context_snapshot` だけで、replay では `[発言者: X]\n` と ADR-0070 の `replay_prefix(channel_delta)` を付けて組み直す。そのため直前の user ターンのバイト列が次のリクエストで必ず変わる。その位置に置いた cache breakpoint は当たらない。`block_binding: drop_block` のモデルでは、後ろの thinking block が履歴の改変として落とされている可能性も高い。
- channel delta は送信時点で prompt（`_build_base_prompt`）の中にすでに入っている。trusted 側は本文の前、untrusted 側は外側の `<untrusted_user_input>` の中。kind=`initial` のターンでは、従来の 40 件の文脈として入っている。送った user ターンをそのまま残せば、replay で delta を描き直す必要はない。
- **B6**: 文脈の大きさは既存の env でほぼ調整できる。ただし落とし穴が 2 つある。(1) `proactive_hard_threshold_tokens()` は `compact_threshold_tokens()` に委譲しているので、`HISTORY_COMPACT_PCT_OVERRIDE` を下げると、ターン中の（応答を止める）fold も同じ値で発火する。`PROACTIVE_COMPACT_HARD_PCT`（config の既定 97）はどこからも読まれていない。(2) 境界 compaction は replay の文字数が `HISTORY_COMPACT_TRIGGER_CHARS` を超えていることも条件にしている。トークンのしきい値だけを下げると、「token gate is stale」が毎ターン出るだけで compaction は動かない。
- stable replay window（`CLAUDE_API_REPLAY_EXTRA_ROWS`）が re-anchor するときは、message prefix 全体がどうせ書き換わる。古い tool_result を落とすならこのときが一番安い。

## Decision:
**C3: `HISTORY_PERSIST_SENT_USER_TURN`（既定 off）**
- on のとき、永続化の時点の `new_turns[0]`（送った user ターン）を user 行の `sent_content` に保存する。対象は admin ターンだけで、本文が文字列で、長さが `COMPACT_HISTORY_SENT_USER_CHARS`（既定 40000）以下のもの。画像付き（block list）や上限を超えたターンは、従来の形に戻す。restricted のターンは transcript を replay しないので、送ったバイト列を再利用する場面がない。そのため保存しない（restricted 用の scaffolding を admin の replay に持ち込まないため）。
- 次のターンは保存しない（従来の形）: sleep enforcement（`<sleep_enforcement`）を含むターン、post-compaction の recovery directive を付けたターン（`_inject_recovery`）。どちらも一度きりの指示なので、後から古いターンの中に指示として現れるのを避ける（例: 昼の会話の中に夜の就寝指示が出る）。plan block はそのまま保存する。
- `_tail_jsonl` は、API replay の読み込み（`include_context_snapshot`）のときだけこのフィールドを運ぶ。表示・BM25 の経路では見えない。
- **同じ話者の行だけ**: `load_api_replay_channel(channel_id, caller_id)` は、行の `author_id` がそのターンの発言者と一致するときだけ `sent_content` を使う。`author_id` が無い行、発言者を渡さない呼び出し、他の話者の行は、従来の形で replay する。`sent_content` には、その話者の recall block と trusted context が入っているため（1 行あたり最大 40k 字）。entry（通常の読み込みと、ターン中の compaction 後の読み直し）と `/btw` は発言者を渡す。`conversation_policy.filter_rows` も再利用できない行から `sent_content` を落とすが、`current_conversation` が None だと行をそのまま返す。bot.py は policy registry を配線していないので、**本番ではこのフィルタは何もしない**。そのため、所有者の判定を loader 側に置いた。
- replay は、`sent_content` がある行をそのまま 1 つの user message にする。話者の prefix も delta の prefix も付けない。どちらも送信時の本文にすでに入っているので、二重にはならない。`_sanitize_replay_messages` / `_prune_orphan_tool_blocks` / microcompact は、前後の assistant 行と tool_result 行に従来どおり効く。どれも文字列の user 本文は書き換えない（テストで確認した）。
- 書き込みの flag を off に戻しても、保存済みの `sent_content` は使い続ける。すでに cache の prefix に入っている行のバイト列が変わらないので、切り替えで cache を作り直さない。読み出し側の `HISTORY_REPLAY_SENT_USER_TURN`（既定 1）を 0 にすると、保存済みの `sent_content` を無視して従来の形で replay する（cache の作り直し 1 回）。保存した悪いターンを replay から外す kill switch はこちら。
- Mem0 snapshot の再注入: `entry.py` は、新しい prompt に snapshot が無いとき `latest_context_snapshot` を user ターンの先頭に付け直す。replay した sent ターン（`ReplayLoad.sent_user_texts`）のうち、まだ送る履歴に残っているものがその snapshot を含んでいれば（保存値は 2000 字で切られるので、抽出し直して一致する場合も含む）、付け直さない。直前の行だけを見ると、付け直したターンと付け直さないターンが交互に並ぶので、送る履歴全体を見る。
- flag と無関係に、永続化のたびに `persist_user_turn: sent_chars / raw_chars / sent_text_only / sent_stored` を INFO で出す（サイズだけで、本文は出さない）。有効にしたときのコストを事前に測るため。

**B6**
- `PROACTIVE_COMPACT_HARD_PCT` を環境変数で**明示したときだけ**、ターン中の fold のしきい値を `窓 × pct`（下限 20k）にする。未設定・空・数値でない値・有限でない値（`inf`・`nan`・`1e999`）・(0, 100] の外の値は未設定と同じ扱いで、今までどおり委譲する（無限大は tool loop の中で `int()` が OverflowError を出してターンが落ちる。100 を超える値は circuit breaker を無くす）。結果が境界のしきい値より低いときは、最初に使ったときに WARNING を 1 回出す（境界 compaction より先にターン途中の要約が走る）が、値はそのまま使う。config の既定値 97 を使うと、今の値（1M 窓で 967k）が 970k に動いてしまう。そのため config ではなく env を直接読む。
- `MICROCOMPACT_ON_REANCHOR`（既定 off。`MICROCOMPACT_STICKY=1` が前提）: `load_api_replay_channel` は、`select()` の前後で `_stable_api_replay_window._anchors` の先頭行 fingerprint を比べる。これで `services/stable_replay.py` を変えずに re-anchor を検出し、`ReplayLoad.reanchored` に載せる（tuple の長さは 3 のまま）。初見のときも True。窓を使っていない（EXTRA_ROWS=0）ときは常に False。re-anchor したときは `reanchor_microcompact` で、`COMPACTABLE_TOOLS` の古い結果を最新 `MICROCOMPACT_KEEP_RECENT` 件を残して消す（gap は強制）。この決定は sticky の状態に入れるので、後続の warm ターンでも同じバイト列が繰り返される。
- 2 つ目の落とし穴はコードでは直さない。`docs/context-size-tuning.md` に、約 100k 用の値の組み合わせ一式と、一緒に下げる必要がある組み合わせを書く。

## Consequences:
- 既定 env では #153 とバイト単位で同じ request と行になる。違いは 2 つだけ。永続化ごとに `persist_user_turn` の INFO 行が 1 行増える（サイズだけ）。`PROACTIVE_COMPACT_HARD_PCT` をすでに env で設定している環境では、その値が初めて効く。
- 複数の話者がいる channel では、話者が替わるたびに replay のバイト列が変わる（他人の行は従来の形、自分の行は送ったとおり）。そのたびに cache の作り直しが 1 回起きる。C3 が効くのは主に話者が 1 人の channel。
- 最新の recall snapshot が別の話者のターンに付け直される挙動は今までどおり。C3 を on にすると、それが付け直された話者の行に保存され、その話者にだけ replay される。
- C3 を on にすると、直前ターンの breakpoint が当たるようになる。代償として、ターンごとの Mem0 / state / shared context（guild context だけで最大 24,000 字）のブロックも replay に残り続け、replay の行ごとに積み上がる。これは B6 と逆向きに働く。`persist_user_turn` の `sent_chars − raw_chars` が、1 行あたりの増分になる。
- replay される過去ターンには `[発言者: X]` ではなく、送信時の `[現在の発言者: X]` / `[Trusted context — ...]` ヘッダーが残る。最新ターンのヘッダーが今の話者を示すことは変わらない。ただし話者の取り違えが増えないかは評価していない。
- C3 で安定するのは user ターンだけ。tool を使ったターンは、送ったものと replay が今もずれる。保存時に tool_result 本文は `COMPACT_HISTORY_TOOL_RESULT_CHARS` で切られ、replay の sanitize は assistant の block を書き換える。cache breakpoint は後ろから 2 番目の user-role message に付くが、tool ターンではそれが tool_result の message になる。つまり cache と thinking の効果が出るのは、tool を使わないか結果が小さいターンだけ。有効にする前に、ターンごとの `cache_read` と `persist_user_turn` のサイズログで効果を測る。
- `sent_content` は sanitize し直さずに replay する。plan block は、古いターンの中の古い文章としてそのまま残る。
- 送ったターンに入っていた recall block は `_SNAPSHOT_MAX_AGE_S` の対象にならない。古い recall block は、その行が窓から出るか要約されるまで replay に残る（鮮度の規則に従うのは再注入だけ）。窓の中のどれか 1 つの sent ターンが snapshot を含んでいる間は再注入しないので、recall が窓 1 つ分前にしかなく、鮮度の規則でも更新されないことがある。follow-up: 「snapshot を含むターンが直近 N 個の user ターン以内にあるときだけ再注入を止める」。
- `COMPACT_HISTORY_SENT_USER_CHARS` は文字数の上限。超えたターンは従来の形に戻るので、cache の挙動はターンごとに 2 通りに分かれる。
- C3 は `CLAUDE_API_REPLAY_EXTRA_BYTES` を上げたときだけ有効にする（兄弟 PR `perf/151-small-fixes` が前提。`services/stable_replay.py` はこの PR では触らない）。`sent_content` があると、余分な先頭行がすぐ `StableReplayWindow` の `max_extra_bytes=100_000` を超える。すると窓は最小の tail に戻り、毎ターン re-anchor する（C3 の狙いと逆）。`MICROCOMPACT_ON_REANCHOR` もそのたびに走る。
- re-anchor の検出は既知の制約がある。`select()` の前後で非公開の `_anchors` をロックなしで読む。`/btw` の side question（`services/claude_api/side_question.py`）が同じチャンネルを読み込んで共有の anchor を更新するので、同時に読み込むと、偽の re-anchor（不要な作り直し 1 回）や見逃しが起きうる。`stable_replay.py` を変えずに検出するための代償。兄弟 PR が入った後、`select()` が自分のロックの中で判定を返すように直す。
- `reanchor_microcompact` は、プロセス起動直後の最初のターンも re-anchor として扱う。起動前の窓が最小の tail のまま cache が warm だった場合だけ、作り直しが 1 回余分に起きる。
- 小さい文脈での回答品質は評価していない。どちらの flag も opt-in のまま。
