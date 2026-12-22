# ADR-0079: 短い雑談ターンだけ per-message effort で effort を下げる

## Status: accepted

## Context:
#151 の B5。
- 応答の effort は top-level の `output_config.effort`（`CLAUDE_EFFORT`、既定 medium）で全ターン共通。ターンごとに top-level を変えると messages の cache が切れる（下の実測 6）。
- per-message effort は `{"role": "system", "content": [], "output_config": {"effort": X}}`（marker）を user ターンの直後に置くと、その応答から次の marker まで X で動く。
- 実 API での確認（2026-12-22、claude-opus-5-5、小さい request 20 件）:
  1. 既存の `MODEL_BETAS`（`per-turn-control-2026-07-01` を含む）のままで marker は HTTP 200。新しい beta は要らない。
  2. `effort: "bogus"` は 400 invalid_request_error。message は `messages.1.output_config.effort: Input should be 'low', 'medium', 'high', 'xhigh' or 'max'`。
  3. thinking を含む出力 token: top-level high が 674・747（n=2）、marker low が 481・497（n=2）、top-level low が 474（n=1）。
  4. marker 自体は cache key を壊さない。marker を残した 2 ターン目は cache_read 8178/8178。3 ターン目に 2 個目の marker（high）を足すと 8194。後ろに thinking のない最初の marker を消すと 8209 で全部 read。
  5. thinking block を持つ assistant ターンの前に marker を挿入すると、200 だが thinking が黙って落ち（drop_block）、その後ろの prefix が作り直される（cache_create 15 → 212、モデルが考え直して出力 175 token）。送ったものを送ったとおりに replay しないと、400 ではなく thinking の連続性と cache を失う。
  6. top-level を high → low → high と変えると、3 ターン目の read は 903 以上のうち 530 だけ。3 ターン目も low なら 903 を read。
  7. claude-opus-4-8（既定の refusal fallback 先）に marker を送ると 400 invalid_request_error。message は `output_config.effort requires a model that supports per-turn effort; this model does not`。marker のない同じ request は 200。
- 未確認: beta がない場合の 400 の文言、server-side `fallbacks` と marker の併用、日付付き id、長い tool loop。対応表のうち live probe したのは claude-opus-5-5 だけで、残りの id は文書上の対応（未 probe）。それらはモデルごとの fail-safe に頼る。

## Decision:
**判定（`EFFORT_ROUTER_ENABLED`、既定 false）**
- `bot_pipeline/model.py` が Claude provider のときだけ `router.effort_route_checks()` を呼ぶ。`/effort` の override があるときは呼ばない。結果（`EffortRoute`: level・文字数・各条件）は ContextVar で entry に渡す。Codex の経路と `call_with_tools` の引数は変えない。
- 判定は 2 段。`EFFORT_ROUTER_STRICT`（既定 true）のときは、下の否定条件に加えて、本文が雑談の語彙（`router._CHAT_LEXICON`: 挨拶、お礼と謝罪、相づち、反応と気持ち）だけでできていることを求める（`lexicon_only`）。空白・句読点・絵文字・波線・語末の長音・文末の助詞（ね/よ/な/わ など）を除いて判定し（語の中の長音は残す。落とすと「マージ」が「マジ」に読める）、知らない語は設定どおりの effort に倒す。「やって」「進めて」「いいよ」のような着手の語は語彙に入れない。
  - 理由: 否定の cue を並べる方式は、3 回のレビューで収束しなかった（「明日の天気」のような裸の名詞は開いた集合）。代償として、low になるターンはずっと少なくなる（未計測）。`false` にすると否定条件だけの緩い判定になる（opt-in）。
- 否定条件（両方のモード。すべて満たしたときだけ `EFFORT_ROUTER_LOW_EFFORT`、既定 low。cue は NFKC にしてから照合する）:
  - 添付がない。
  - 長さが `EFFORT_ROUTER_MAX_CHARS`（既定 200）以下。長さは本文に channel delta の行を足して数える。
  - URL・コード（fence、traceback、例外名、プロンプト行）がない。
  - 返信（`message.reference`）でも転送（`message_snapshots`）でもない。形が読めないときは両方とみなす。
  - 「続けて」「はい」「ok」「go」「2番で」のような継続・相づちではない。文中の着手の語（確認・選択、やり直し・取り消し、中止: それで/やっといて/進めて/もう一回/もっかい/再度/キャンセル/やめて、do that、the second option、revert/undo/retry/again）もない。
  - 作業の合図（deploy/fix/run、して/直して/回して/どうなった/あれ など）、運用・診断・死活の語（ログ/本番/反映/エラー/バグ/原因/遅い/落ち/直/動い/止ま/壊れ/おかしい/つながらない/リスタート/デッドロック、error/bug/stuck/hung/timeout/not working/how come、why/なんで/なぜ/どうして）、調べものの語（天気/何時/まとめ/メモ/予定/ビットコイン、pls/tldr）、記憶の動詞（忘れて/消して/覚えて、forget/remember）がない。
  - 疑問（？、何/いつ/どこ/誰/どれ/どう、what/when/where/who/which/how/why）と依頼の形（〜て で終わる、てくれ/ください/といて/とって/して/お願い、please）がない。「それ」「ん」「うーん、それ」のような指示語だけの断片でもない。
  - 従来の条件（score 0、MCP が BASE だけ、recall なし、投資でない、deliberate でない）を満たす。
  - entry で、replay の直前のターンが tool（`tool_use`/`server_tool_use`）を使わず、checkpoint・auto-resume でもない。その回答の最後の行が ？ で終わらず、提案・質問の語（よろしいですか/ますか/ましょうか/でしょうか/どちら/どれ/いかが/教えてください/A案、shall I/want me to/let me know/what do you think など）も含まない。番号付き・箇条書きの行もない（短い返事がその答えになり、作業が始まるため）。
  low は tool loop 全体に効くので、迷うものは low にしない。

**marker（送ったとおりに保存し、そのまま replay する）**
- user 行の `effort_marker` には、その request に marker が実際に入っていたときだけ `output_config` を保存する。replay は保存した marker を user message の直後にそのまま戻し、何も導出しない。ADR-0078 の `sent_content` がある行では、逐語の user ターンの直後に来る。
- ライブのターンは、組み立て中の request の marker を top-level の effort（`/effort` の level か `CLAUDE_EFFORT`）から順にたどり、いま効いている level を求める。求める level（`/effort` > router > top-level）と違うときだけ marker を 1 個置く。router が low でないのに replay の low が効いているときは、top-level に戻す marker になる。
- 置き場所は `run_agent_loop` が user ターンを足した直後（ContextVar `live_effort_marker`、loop が読んだ時点で消費）。auto-resume・revision・Agent の subagent には付かない。breakpoint は user message にしか付かないので、marker に `cache_control` は付かない。prefix audit は message の `output_config` を hash に含める。
- 送ってよいのは次の 3 つを満たすときだけ。それ以外の request からは replay の marker も外す。
  - 主モデルと server-side の fallback 先（request の `fallbacks` に書いた先。サーバーは新しい request なしでそちらに切り替えうる）が、すべて対応表の id そのもの（日付 `-YYYYMMDD` は付いてよい）である。
  - fail-safe で止まっていない。
  - `EFFORT_MARKERS_REPLAY` が 0 でない。
- client 側の refusal 再送は別の request なので、この条件に入れない。loop は request ごとに、そのモデルが marker を受けないなら marker を外して送る（`messages_for_model`、`tool_loop.py` からの呼び出し 1 つ）。履歴は変えないので、主モデルに送った marker は送ったとおりに保存される。別モデルでの再送は cache も thinking の連続性もどのみち失う。
- fail-safe: marker を含む request が 400 で、エラーの message 欄が `^messages\.\d+\.output_config`、または実測 7 の文言で始まるとき、そのモデル id だけをプロセス内で止める（WARNING 1 回）。そのうえで marker なしで 1 回だけ再送する。関係のない 400 では止めない。
- `/btw` は送れるときは自分の effort に戻す marker を付け、送れないときは marker を外す（保存しない）。
- INFO ログは router を呼んだか marker を送ったターンだけに出す。中身は `sent`・`marker`・`reason`（routed/forced/restore/in_force/unsendable/previous_turn/checks）・level・文字数・各条件の真偽で、本文は出さない。
- protected の変更は `tool_loop.py`（marker を足すのと、モデルごとに外す呼び出し）と `message_codec.py`（正規化で通すだけ）に絞った。`request_shape.py` と `client.py` は変えていない。この PR の最後の commit で manifest と `PROTECTED_EVIDENCE_DIGEST` を再固定した。兄弟 PR（MCP 読み取りツールの並列実行）も `tool_loop.py` を再固定するので、後からマージする方が manifest の行と digest を計算し直す。

## Consequences:
- **既知の制約: routed のターンが想定外に tool を使うと、low が tool loop 全体に残る。** whitelist はこれを減らすが、なくせない。後続案は escalation（low で routed のターンの最初の tool_result の後に、戻す marker を送る）。ただし API の文書では marker は新しい入力を持つ user ターンの後でしか効かず、tool_result だけのターンは数えない。先に live probe が要る。
- 既定 env では #153 とバイト単位で同じ。router は off、保存済みの marker もないので、system message も行のフィールドも出ない。例外は下の「router を off に戻したとき」。
- flag は既定 off のまま。on にすると、主モデルが claude-opus-5-5 なら、refusal fallback 先が既定の claude-opus-4-8 のままでも marker が出る（fallback の設定を変える必要はない）。コード上の既定 `CLAUDE_MODEL`（claude-opus-4-8）は marker を受けない。主モデルが Fable で、server-side の `fallbacks` が Opus 4.8 を指す間も、marker は出ない。
- refusal で Opus 4.8 に切り替えた再送には marker が付かず、行には主モデルに送った marker が残る。sticky pin で Opus 4.8 が実効モデルの間は送るときに外し、新しい行にも書かない。pin が切れて主モデルに戻ると、保存済みの marker がそのまま replay される。
- on にしたら最初にターンごとの `cache_read` を見る。次に実測 5 の thinking 落ちを見る（marker の後で cache_create や出力 token が跳ねていないか）。
- router を off に戻したとき（flag off でも #153 と同じにならない例外）: on の間に書いた行の marker は replay され続け（バイトは安定）、次のターンで top-level に戻す marker が 1 個送られて、その行に保存される。完全に止めるスイッチは `EFFORT_MARKERS_REPLAY=0`。全部外すので、channel ごとに cache の作り直しが 1 回起き、外した marker の後ろの thinking は落ちうる。
- 非対応モデルに切り替えたターンは marker なしで送る（モデルが変わると cache はどのみち切れる）。対応モデルに戻ると、保存済みの marker がそのまま戻る。fail-safe はプロセス内だけで、再起動すると marker が戻り、作り直しが 1 回起きる。拒否が続くなら、プロセスとモデルごとに 400 と再送が 1 回ずつ出る。
- 窓のスライドや要約で行が抜けると、その行の marker も一緒に抜け、残りのターンで効く level が変わる（prefix はどのみち作り直し）。ターン中の proactive compaction が、ライブのターンが頼っていた marker（replay の low）を落とすと、そのターンの残りは top-level の effort で動く（安全な側）。
- api_messages の展開を持たない古い行では tool の使用が見えないので、直前ターンの判定は甘くなる。逆に、strict の語彙の gate と、回答が質問で終わる雑談の後を low にしない条件で、routed の割合は大きく下がる（未計測）。
- auto-resume と revision の loop の中で起きた marker の拒否は fail-safe を通らない（WARNING を出して checkpoint・下書きを残す既存の処理で終わる）。そのモデルの marker は、次に主 request で拒否されたときに止まる。
- 同じ channel のターンは `bot.py` の channel ごとの FIFO（`_get_channel_sema`）で直列になるので、walk と保存は競合しない。`/btw` はここを通らないが、何も保存しない。
- low での回答品質は評価していない。未確認の項目は Context に書いたとおり。
