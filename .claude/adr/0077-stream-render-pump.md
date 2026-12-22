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
- 間隔: 空白でない最初の preview はすぐ投稿する。2回目は 0.5s 後、それ以降は 1.5s ごと。間隔は描画が終わった時刻から数える（`last_edit` も描画後に更新）。slot が queue に1つだけのときは、間隔が空くまで待って最新値を描く（trailing edge）。後ろに別の仕事があるときは待たずに描く。
- 本文の commit（`incremental_send`）と最終描画（`render_incremental(final=True)`）は、pump を待たずに割り込む方式にした。text の世代番号を上げて、未描画の text slot を捨て、`_render_lock` を取って描く。pump は lock を取った後に世代を確かめるので、古い preview が commit の後に描かれることはない。`incremental_send` は今まで通り await される。
- `prepare_response` の先頭で `settle_stream()` を呼ぶ。未描画の text preview を捨て、描画中のものを待つ。`live_sent_any` の判定の後に下書きが現れることはない。
- `aclose()` は `release_renderer` から呼ぶ（冪等）。未描画の preview は捨てる。積まれた finalize と描画中の送信は最大 `PUMP_CLOSE_WAIT_S`（5s）まで待つ。送信が返ってから `_register_delivery` / `record_message` までは pump の中で続けて await するので、上限内に終われば投稿済みの下書きは必ず登録される。上限を過ぎたら task をキャンセルする（今のターンのキャンセルと同じ扱い）。`aclose` 自身がキャンセルされた場合も pump をキャンセルする。
- 描画中の例外は warning を出して捨て、pump は止めない。
- `tool_loop.py` は release gate の hash で固定されているので変えていない。callback がすぐ返るようになるだけ。`bot_pipeline/model.py` も変えていない。
- `"0"` で今まで通り。callback の中で描画を await し、上の間引きの不具合も含めて元の挙動に戻る。

## Consequences:
- SSE の読み取りが Discord の REST や rate limit の sleep を待たなくなる。rate limit の sleep そのものは消えず、pump の中に移るだけ。見える遅れが縮むかは、`[TURN_TIMING]` の `first_text_delta` と `first_draft_sent` の差で確かめる。実測はしていない。
- delta が速く届くときは、最新値だけを描くので編集回数が減る。一方で、まとまりの最後に trailing edge の編集が1回増えることがある。
- 中断やエラーのときは、`release_renderer` で `aclose` が呼ばれるまでに、描画中か期限の来た描画が1回だけ着地しうる。今は stream の await が止まった時点で描画も止まっていた。
- 既存テストのうち、preview をその場で描く前提のもの（`tests/test_bot_ui_plan.py`、`tests/test_bot_ui_scratch.py`、`tests/unit/test_edit_or_repost.py::TestDraftRepost`）は、fixture で `STREAM_RENDER_DECOUPLED=0` に固定した。アサーションは変えていない。pump 側は `tests/unit/test_live_renderer_pump.py` で確かめる。同じ preview と finalize の列が、両モードで同じ Discord 呼び出しになることも含む。
