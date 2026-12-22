# ADR-0076: 受付処理の背景化と MCP 選択の prewarm

## Status: accepted

## Context:
#151。本番では、到着から最初のログ行まで p50 1.49s、最初のモデル token まで p50 10.5s かかる。`on_message` は recall を始める前に、guild context の受信記録、状態メッセージの返信（`⏳ 考え中...`）、リアクション（⏳/👀）を順に await していた。どれも Discord の REST 往復なので、その分だけ recall の開始が遅れる。`call_with_tools` の MCP 選択と replay の読み込み（`_prepare_mcp_and_replay`）は recall の結果を使わないのに、recall とプロンプト組み立ての後で実行していた。添付は group（本人 / 返信元）ごと、種類（画像 → テキスト → その他）ごとに直列にダウンロードしていた。

## Decision:
**A7: 受付の背景化**（`TURN_ACK_BACKGROUND_ENABLED`、既定 `"1"`、`bot_ui.py`）
- `admit_message`、`ticket.wait()`、`stage_request` は今まで通り await する。
- `guild_context.observe` は `on_message` の最初の文で eager task として起動する（`_track_eager_task`）。最初の中断点まで同期で走るので、`_store_lock` の待ち行列に入る順番は await していたときと同じ。後続の `context_for`（同じ lock、FIFO）や、同じ gateway batch で届く削除・編集イベントより前に並ぶ。中断前の例外（`enabled()` / `_message_record`）は、await していたときと同じく呼び出し元に上がる。lock 取得後の例外は observe 自身が握って warning を出す。
- 状態メッセージの最初の返信は tracked task で投稿する。`_write_status`・`reposition`・`delete_if_alive`・`edit_final`・`close` は `_write_lock` の中でこの task を待つ。待つのは1ターン合計で最大 `INITIAL_REPLY_WAIT_S`（5s）まで。一度待ちきれなかったら、以後の書き手（close を含む）はもう待たない。`asyncio.wait` で待つだけなので、task をキャンセルしない（キャンセルした POST でもメッセージは作られうるため）。待ちの判定は `task.done()` で行い、その間に await を挟まない。上限ちょうどで届いた返信は、ここで「届いた」と見なされるか、再開したときに放棄の印を見るかのどちらかになる。
- 終端の書き手（削除・最終編集・close）が待ちきれなかったときは、「放棄」の印を付ける。返信が後から届いたら、届いた側が自分で消す。close 後に届いた場合も同じ。こうして持ち主のいない spinner を残さない。
- 返信が失敗したとき（HTTPException）は今と同じく、状態メッセージ無しでターンを進める。エラー経路の分岐は `status.status_msg is not None` から `status.has_status_message()` に変えた。返信がまだ投稿中なら True を返し、そのときは `edit_final` を選ぶ。`has_status_message()` は問い合わせだけで状態を変えない。
- `edit_final` は、背景の返信が失敗した、または上限までに届かなかった（届いたら自分で消える）ために書き込み先が無いとき、注記を `message.reply` で、それも失敗したら `channel.send` で単独に投稿する。保留の注記（privacy epoch）と待機中キャンセルの経路は `has_status_message()` を見ずに `edit_final` を呼ぶので、ここで拾わないと注記が消える。一度届いた状態メッセージが後で消えた場合や、フラグ `"0"` の同期返信が失敗した場合は、今まで通り何も投稿しない。
- runtime が停止処理に入っていて tracked task を受け付けない（`RuntimeError`）ときは、その場で返信を await する（フラグ `"0"` と同じ）。
- リアクションは `ReactionMarker` に集めた。追加・付け替え・削除は、メッセージごとの task の鎖の1つずつの輪になる。各輪は前の輪の完了を待つので、削除が追加を追い越すことは無い。片付け側は最大 `REACTION_CLEAR_WAIT_S`（5s）だけ待つ。上限を過ぎてもターンがキャンセルされても、削除は鎖に残って最後に走る。最初の輪は eager 起動なので、`add_reaction` が同期で失敗した場合は今まで通り呼び出し元に例外が上がる。
- `"0"` で、今まで通り全部を順に await する。

**A4: MCP 選択と replay 読み込みの prewarm**（`TURN_PREWARM_ENABLED`、既定 `"1"`、`services/turn_prewarm.py`）
- Claude provider の admin ターンで、`stage_request` と privacy ブロック（`retire_native_context`）の後に `_prepare_mcp_and_replay` を tracked task で起動する。結果は ContextVar `current_turn_prewarm` に置く。`ticket.wait()` の後なので、前のターンの履歴追記（`call_with_tools` が `ticket.release()` より前に await している）はもう読める。
- `call_with_tools` は、key（`raw_user_text`、channel、user、conversation policy オブジェクト）が一致すれば結果を1回だけ使う。key が違う、prewarm が失敗した、キャンセルされた、のどの場合も、今まで通りその場で実行する。その場で実行したときの例外は、そのまま上に上がる。
- 起動するのは、モデル境界（`bot.call_with_tools`）が本物の `call_with_provider` のときだけ。差し替えた境界（テストや外部の統合）は prewarm を使わないので、無駄な MCP 選択（semantic 方式なら embedding 呼び出し）を走らせない。
- `on_message` の finally で、`ticket.release()` の後にキャンセルして完了を待つ。done-callback で例外を回収するので、使われなかった失敗が「never retrieved」として出ることは無い。
- OAuth token の確認は prewarm しない。prewarm はキャンセルされうるので、走っている refresh を巻き込むと、回転済みの refresh token を失うおそれがある。

**C9: 添付の並行取得**（`TURN_ATTACH_OVERLAP_ENABLED`、既定 `"1"`、`bot_pipeline/context.py`）
- group ごとに「画像 → R2 staging」とテキストを並行に取り、両方の後でその他の添付を取る。その他の添付は、画像とテキストの検証済み記録を参照するので後に回す。group 同士も並行に取る。group ごとに task が分かれるので、reuse scope（task の中で set する ContextVar）は共有されない。ダウンロードの同時数は、モジュール共有の `_download_semaphore` が今まで通り 3 に抑える。
- 結果、`on_message` が片付けるパス、上に上がる例外は、すべて元の group と種類の順に並べる。失敗やキャンセルがあっても、ディスクに落ちたファイルは finally で片付け対象に渡す。テキストが失敗しても、走っている画像の取得は打ち切らずに終わるまで待つ（書きかけのファイルを片付けから漏らさないため）。
- `"0"` で、今まで通り group ごとに画像 → テキスト → その他の順、group も1つずつ取る。

## Consequences:
- recall の開始が、状態メッセージ返信とリアクションの REST 往復を待たなくなる。効果は `[TURN_TIMING]` の `staged` と `recall_start` の差で確かめる。
- prewarm の効果は控えめな見込み。消えるのは `prep_start → prep_end` のうち MCP 選択と replay 読み込みの分だけで、それも recall より短いときに限る。実測はしていない。
- prewarm の replay 読み込みは `StableReplayWindow.select` を通るので、使われずに捨てられた場合も anchor を記録する。その場で読み直すと同じ行に同じ anchor が見つかり、同じ窓が選ばれる。違いは記録時刻が少し早まることだけで、害は無い。
- prewarm した replay の snapshot は、古くなりうる幅が広がる。今は「読み込みから API 呼び出しまで」だった幅が「prewarm 起動から API 呼び出しまで」になり、recall とプロンプト組み立ての時間が加わる。その間の `/clear` や背景の compaction（要約の追記、退避）は、このターンの replay には載らず、次のターンから効く。prewarm は `call_with_tools` の並行数 semaphore の外で走る。
- prewarm の後でターンが落ちた場合（recall の失敗、キャンセル、privacy epoch の保留など）、MCP 選択は無駄になる。semantic 方式なら embedding 呼び出しが1回余計に出る。finally でキャンセルするので、走り続けはしない。
- `_track_eager_task` は `asyncio.Task(..., eager_start=True)` を使うので、Python 3.12 以上が要る。
- 失敗の二重発生（状態返信が 5s 以内に届かず、そのうえエラー）のときは、中断の注記が `channel.send` ではなく `message.reply` で出る。
- 終端の書き込みは、返信が詰まっているとき最大 5s 待つ。今までターンの先頭で払っていた待ちが、末尾に移る。待つのは1ターンで1回だけなので、片付けが 10s に伸びることは無い。
- 既存テストの変更: `tests/unit/test_attachment_reuse.py::test_context_seams_keep_provenance_scopes_separate`。group が並行になったので、呼び出し順ではなく group の識別で突き合わせ、「その他」が自分の group の scope で走ることを確かめる形に変えた。group 0 が遅く group 1 が先に終わる場合と、フラグ `"0"` の場合も加えた。
- 新しいテスト: `tests/unit/test_status_initial_background.py`、`tests/unit/test_turn_prewarm.py`、`tests/unit/test_attachment_overlap.py`。
