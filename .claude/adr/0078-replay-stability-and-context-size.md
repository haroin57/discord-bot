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
- `_tail_jsonl` は、API replay の読み込み（`include_context_snapshot`）のときだけこのフィールドを運ぶ。表示・BM25 の経路では見えない。`conversation_policy.filter_rows` は、再利用できない行から `context_snapshot` / `channel_delta` と一緒にこれも落とす。
- replay は、`sent_content` がある行をそのまま 1 つの user message にする。話者の prefix も delta の prefix も付けない。どちらも送信時の本文にすでに入っているので、二重にはならない。`_sanitize_replay_messages` / `_prune_orphan_tool_blocks` / microcompact は、前後の assistant 行と tool_result 行に従来どおり効く。どれも文字列の user 本文は書き換えない（テストで確認した）。
- フィールドは **flag の値によらず常に使う**。off に戻しても、すでに cache の prefix に入っている行のバイト列は変わらないので、切り替えで cache を作り直さない。off にした後は新しい行に書かないだけで、書いた行は窓から出るか要約されるまで、送ったバイト列のまま replay される（即座に元の bytes へ戻す kill switch ではない）。
- flag と無関係に、永続化のたびに `persist_user_turn: sent_chars / raw_chars / sent_text_only / sent_stored` を INFO で出す（サイズだけで、本文は出さない）。有効にしたときのコストを事前に測るため。

**B6**
- `PROACTIVE_COMPACT_HARD_PCT` を環境変数で**明示したときだけ**、ターン中の fold のしきい値を `窓 × pct`（下限 20k）にする。未設定・空・0 以下・数値でない値なら、今までどおり委譲する。config の既定値 97 を使うと、今の値（1M 窓で 967k）が 970k に動いてしまう。そのため config ではなく env を直接読む。
- `MICROCOMPACT_ON_REANCHOR`（既定 off。`MICROCOMPACT_STICKY=1` が前提）: `load_api_replay_channel` は、`select()` の前後で `_stable_api_replay_window._anchors` の先頭行 fingerprint を比べる。これで `services/stable_replay.py` を変えずに re-anchor を検出し、`ReplayLoad.reanchored` に載せる（tuple の長さは 3 のまま）。初見のときも True。窓を使っていない（EXTRA_ROWS=0）ときは常に False。re-anchor したときは `reanchor_microcompact` で、`COMPACTABLE_TOOLS` の古い結果を最新 `MICROCOMPACT_KEEP_RECENT` 件を残して消す（gap は強制）。この決定は sticky の状態に入れるので、後続の warm ターンでも同じバイト列が繰り返される。
- 2 つ目の落とし穴はコードでは直さない。`docs/context-size-tuning.md` に、約 100k 用の値の組み合わせ一式と、一緒に下げる必要がある組み合わせを書く。

## Consequences:
- 既定 env では #153 とバイト単位で同じ挙動になる。例外は、`PROACTIVE_COMPACT_HARD_PCT` をすでに env で設定している環境だけ。そこでは設定した値が初めて効く。
- C3 を on にすると、直前ターンの breakpoint が当たるようになる。代償として、ターンごとの Mem0 / state / shared context（guild context だけで最大 24,000 字）のブロックも replay に残り続け、replay の行ごとに積み上がる。これは B6 と逆向きに働く。`persist_user_turn` の `sent_chars − raw_chars` が、1 行あたりの増分になる。
- replay される過去ターンには `[発言者: X]` ではなく、送信時の `[現在の発言者: X]` / `[Trusted context — ...]` ヘッダーが残る。最新ターンのヘッダーが今の話者を示すことは変わらない。ただし話者の取り違えが増えないかは評価していない。
- `reanchor_microcompact` は、プロセス起動直後の最初のターンも re-anchor として扱う。起動前の窓が最小の tail のまま cache が warm だった場合だけ、作り直しが 1 回余分に起きる。
- 小さい文脈での回答品質は評価していない。どちらの flag も opt-in のまま。
