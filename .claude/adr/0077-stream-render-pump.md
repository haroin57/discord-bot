# ADR-0077: stream preview の描画を pump task に分離

## Status: accepted

## Context:
#151。本番では、回答本文が見え始めるのが、本文の生成開始から p50 1.2s / p90 6.8s 遅れる。

- `tool_loop` は SSE の delta ごとに `text_stream_callback` / `thinking_stream_callback` / scratch の callback を await する。`LiveRenderer` はその中で Discord の REST（返信・編集）を await していた。Discord の rate limit に当たると、discord.py は HTTP 呼び出しの中で sleep する。その間 SSE の読み取りも止まる。p90 の 6.8s は、この rate limit の sleep である可能性が高い（未検証）。
- 間引きには不具合があった。`render_incremental` は描画の前に `last_edit` を更新するので、空白だけの最初の delta や失敗した描画でも 1.5s の窓を使い切る。窓の中で届いた delta は捨てられ、最後の部分は次の delta か commit が来るまで表示されない。

## Decision:
`STREAM_RENDER_DECOUPLED`（既定 `"1"`、`bot_ui.py`）。

- `LiveRenderer` ごとに pump task を1つ持つ。`stream_preview` / `plan_stream_preview` / `scratch_stream_preview` は、種類ごとの slot に最新値を入れて pump を起こすだけで、Discord を await しない（latest wins）。
- `plan_finalize` / `scratch_finalize` は順序付きの barrier として同じ queue に積む。同じ種類のそれまでの preview を描いてから実行し、その後の preview は barrier の後ろに並ぶ。pump は積まれた順に処理する。
- 間隔: 空白でない最初の preview はすぐ投稿する。2回目は 0.5s 後、それ以降は 1.5s ごと。間隔は描画が終わった時刻から数える（`last_edit` も描画後に更新）。描画が失敗しても間隔は進める（失敗した呼び出しを詰めて繰り返さない）。
- slot は期限が来るまで描かない。期限前の slot が queue の先にあっても、後ろの期限が来た slot や finalize は先に処理する。何も期限が来ていなければ、pump は最も早い期限まで眠り（新しい値・finalize・割り込み・close で起きる）、そのとき最新値を描く（trailing edge）。
- 期限前の preview の後ろに同じ種類の finalize が積まれたときは、preview を描かずに捨てる。finalize がすぐ同じメッセージを上書きするからで、ラベル（計画 / 検証、scratch の section）だけ引き継いで要約に残す。
- **編集回数の保証**: 種類ごとの REST 呼び出しは旧経路（最初は即時、以後 1.5s ごと）を超えない。増えうるのは、2回目の 0.5s 後の編集と、まとまりの最後の trailing edge の編集の2つだけ。2種類が交互に届いても、互いの窓を飛ばさない。text と scratch を 20ms ごとに 3s 流すテストで、旧経路が 2 + 2 回、pump が 3 + 3 回。修正前の pump は「後ろに仕事があれば即描画」の規則で 76 + 75 回だった。
- 本文の commit（`incremental_send`）と最終描画（`render_incremental(final=True)`）は、pump を待たずに割り込む方式にした。text の世代番号を上げて、未描画の text slot を捨て、`_render_lock` を取って描く。pump は lock を取った後に世代を確かめるので、古い preview が commit の後に描かれることはない。`incremental_send` は今まで通り await される。
- `prepare_response` の先頭で `settle_stream()` を呼ぶ。未描画の preview（text・計画・scratch）をすべて捨て、積まれた finalize と描画中のものを最大 `PUMP_CLOSE_WAIT_S` まで待つ。`live_sent_any` の判定の後に下書きが現れることはない。
- `aclose()` は `release_renderer` から呼ぶ（冪等）。未描画の preview は捨てる。積まれた finalize と描画中の送信は最大 `PUMP_CLOSE_WAIT_S`（5s）まで待ち、上限を過ぎたら pump をキャンセルする。`aclose` 自身がキャンセルされた場合も同じ。
- 本文の投稿（`_send_content`）は、送信と記録（`_draft_msgs`、`_register_delivery` / `record_message`）を1つの tracked task で行い、呼び出し側は `asyncio.shield` で待つ。pump がキャンセルされても送信と記録の間で切れないので、Discord が作ったメッセージは必ず記録される（孤立した下書きを残さない）。`aclose` はこの task を待たないので、上限を超えて止まることはない。
- runtime が停止処理に入っていて pump の task を作れない（`RuntimeError`）ときは、renderer を閉じた扱いにする。callback は例外を出さずに戻り、以後の preview は捨てる。
- 描画中の例外は warning を出して捨て、pump は止めない。
- `tool_loop.py` は release gate の hash で固定されているので変えていない。callback がすぐ返るようになるだけ。`bot_pipeline/model.py` も変えていない。
- `"0"` で今まで通り。callback の中で描画を await し、上の間引きの不具合も含めて元の挙動に戻る。

## Consequences:
- SSE の読み取りが Discord の REST や rate limit の sleep を待たなくなる。rate limit の sleep そのものは消えず、pump の中に移るだけ。見える遅れが縮むかは、`[TURN_TIMING]` の `first_text_delta` と `first_draft_sent` の差で確かめる。実測はしていない。
- delta が速く届くときは、最新値だけを描くので編集回数が減る。一方で、まとまりの最後に trailing edge の編集が1回増えることがある。
- 中断やエラーのときは、`release_renderer` で `aclose` が呼ばれるまでに、描画中か期限の来た描画が種類ごとに1回だけ着地しうる。今は stream の await が止まった時点で描画も止まっていた。
- privacy epoch の保留（`edit_final` の後に `return`）は `prepare_response` を通らないので、`settle_stream` も呼ばれない。モデル呼び出しが返ってから finally の `release_renderer` までの間に、期限の来た preview や積まれた finalize が種類ごとに1回まで描かれうる。`aclose` がそこで未描画の preview を捨て、残りは上に書いた上限で止める。保留した回答の下書きが既に見えているのは今と同じ。
- 投稿は pump と別の task で走るので、pump をキャンセルしても、送信済みの投稿は Discord の応答を待って記録される。runtime の停止時にはこの task も runtime がキャンセルする。
- 既存テストのうち、preview をその場で描く前提のもの（`tests/test_bot_ui_plan.py`、`tests/test_bot_ui_scratch.py`、`tests/unit/test_edit_or_repost.py::TestDraftRepost`）は、fixture で `STREAM_RENDER_DECOUPLED=0` に固定した。アサーションは変えていない。pump 側は `tests/unit/test_live_renderer_pump.py` で確かめる。同じ preview と finalize の列が、両モードで同じ Discord 呼び出しになることも含む。
