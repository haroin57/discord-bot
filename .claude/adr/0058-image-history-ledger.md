# ADR-0058: チャンネル単位の画像台帳（image ledger）と lazy fetch・キャプションのキャッシュ

## Status: accepted

## Context:
かなえは、チャンネルの過去の画像を後から見直せなかった（#107）。

- メンションのない発言の画像は、一度もダウンロードされない。`_format_msg_body()` は `[Attachment: IMG_0551.jpg]` という文字列を返すだけ。
- メンション付きの画像は `bot.py` の finally と `services/claude_tag.py` の終了処理で `cleanup_attachments` され、ターンが終わると消えていた。`cleanup_stale(3600)` でも消える。
- 画像は `<attached_images>` のパスを Read させる方式。古い tool_result は `context_management` で消され、30分でセッションもリセットされる。そのあと開き直そうにもファイルが無い。
- R2 アーカイブの経路はあるが、kanae では `R2_ARCHIVE_ENABLED` が無効。

先輩の決定（2026-12-03、issue コメント）:
1. 保持期間は**全期間**。自動削除はしない。GC の仕組みだけ作って既定は無効にする。
2. ルートディスクは既に 89% 使用で、空きは 11G（96G 中）。削除の代わりに**空き容量ガード**を入れる。
3. メンションのない画像は、既定で admin の発言の分だけ取り込む（`IMAGE_LEDGER_INGEST_SCOPE=admin|all`）。
4. キャプションは Haiku 4.5（`IMAGE_CAPTION_MODEL`）。失敗したらファイル名だけで続ける。
5. この PR は P1〜P3。P4（R2 ミラー）は R2 が無効なので後回し。

## Decision:
**保存と索引（P1, `services/image_ledger.py`）**
- 保存先は `STATE_DIR/image_store/<channel_id>/<sha256>.<ext>`、索引は SQLite の `STATE_DIR/image_ledger.sqlite`（WAL、0600）。列は issue の案（channel_id, message_id, attachment_id, author_id, trust, filename, sha256, path, width, height, bytes, created_at, last_read_at, caption, caption_model）に `author_name` を足したもの。一意キーは `(channel_id, message_id, attachment_id)`。
- sha256 は**サニタイズ後**のバイト列から計算する。同じチャンネルで同じ画像が来たら、ファイルは1つにして行だけ増やす。キャプションは同じ sha の行で共有する。
- チャンネルごとにディレクトリと検索を分ける。DM とサーバーのチャンネルが混ざることはない。
- 整合性: ファイルを atomic に書いてから行を入れる。消すときは行を先に消し、どの行からも参照されなくなったファイルだけを unlink する。読み出しでファイルが無い行に当たったら、WARNING を出してその行を消す（死んだパスを返さない）。
- ターン終了時の削除はやめる。`cleanup_attachments(_async)` は台帳のパスを除外し、台帳に入らなかった一時ファイルだけを消す。`cleanup_stale_attachments` からも台帳を除外する。R2 の state-sync からも `image_store` を除外する（P4 で明示的にミラーする）。
- 取り込み範囲の規則は1つにまとめる（`should_ingest`）。トリガーの画像も、返信元の画像も、lazy fetch も同じ規則を通る。既定（admin）では admin 以外の画像は保存せず、今までどおりターン終了時に消える。
- 保存のたびに Pillow で decode し、`Image.frombytes` で生の画素から作り直してから再エンコードする。EXIF（GPS を含む）、XMP、ICC、PNG の text chunk、JPEG のコメントは残らない。EXIF の Orientation は、捨てる前に画素へ反映する。

**全期間保存と空き容量ガード**
- `IMAGE_LEDGER_RETENTION_DAYS=0`（既定）は全期間保存。`gc()` は実装してあるが、0 のときは何も触らずに 0 を返す。bot の housekeeping タスク（6時間ごと）から呼ぶ。
- 削除の代わりに、保存の直前に `shutil.disk_usage` で台帳のファイルシステムの空きを見る。`IMAGE_LEDGER_MIN_FREE_BYTES`（既定 5 GiB）を切っていたら新規保存だけを止め、WARNING を1時間に1回出す（`skipped-for-disk`）。応答は止めず、その画像は今までどおり一時ファイルとして扱う。
- 総容量（ファイル数・バイト数・行数）は、起動時と6時間ごと、それと保存時（`IMAGE_LEDGER_SIZE_LOG_INTERVAL_S` 間隔）に INFO で出す。

**lazy fetch（P2）**
- `context_gateway.fetch_channel_context / fetch_thread_context` に `prepare_messages` フックを足した。`_should_include_msg` を通ったメッセージだけを、整形する前に渡す。issue の `_history_visible` は実際には存在せず、この関数が同じ役割を持っている。
- 対象は、新しい順に最大 `IMAGE_LEDGER_LAZY_FETCH_LIMIT`（既定8）枚の、取り込み範囲内でまだ台帳に無い画像。ダウンロードは既存の `attachment_downloader.download_image` をそのまま使う（host allowlist、サイズ・ピクセル数の上限、magic と MIME の一致、完全な decode）。加えて `.attachignore` もチェックする。保存先は ATTACHMENT_DIR の下の専用 tmp ディレクトリにして、ターン側のダウンロードとファイル名が衝突しないようにする。
- 署名付き CDN URL の `ex` が切れていたら、`channel.fetch_message()` で URL を取り直す。署名付き URL のダウンロードが失敗したときも、1回だけ取り直して再試行する。
- 全体に `IMAGE_LEDGER_LAZY_FETCH_TIMEOUT_S`（既定15秒）の上限を付ける。失敗しても履歴自体は返す。
- resume 中のターンはチャンネル履歴を取りに行かない。なので、画像を指す発言が来たときだけ、直近25件を同じ可視性ルールで走査して取り込む（catch-up）。

**プロンプトへの出し方（P3）**
- 履歴の行: `[Attachment: IMG_0551.jpg | img#a1b2c3d4 | caption: ...]`。台帳の行は、lazy fetch のあとに `to_thread` で1回だけまとめて引き、TTL 60秒のキャッシュに入れておく。整形はこのキャッシュを見るので、メッセージごとにイベントループ上で SQLite を叩かない。読み取り系は ingest のロックを取らない。キャプションは1行にし、`<>[]|` と backtick を落として 120 字で切る。
- `<history_images>`: 新しい順に最大 `IMAGE_LEDGER_HISTORY_LIMIT`（既定8）件。img id、パス、発言者、JST の時刻、trust、ファイル名、キャプションを並べ、「必要なときだけ Read で開いて」と指示する。full prompt と lean prompt の両方に入れる。user turn の最後に付くので、それより前の prompt cache は崩れない。
  - admin の呼び出し: trust=admin の画像は trusted ブロック、それ以外は（キャプションも含めて）untrusted ブロックに入れる。
  - 非 admin の呼び出し: 非 admin が投稿した画像だけを出す。パスは出さない。restricted モードには Read が無いので、パスを出してもホストのディレクトリ構成が漏れるだけ。
  - private な会話ポリシーが有効なときは、台帳のブロックも昇格も出さない（台帳は owner 単位でフィルタしていないため）。
- 自動昇格: 今のメッセージにも返信元にも画像が無く、文面が画像を指しているときだけ、直近 `IMAGE_LEDGER_PROMOTE_LIMIT`（既定2、上限2）枚を `<attached_images>` に足す。写真・画像・スクショ・picture などの明示的な語なら、画像の新しさは問わない。これ・さっきの・this one などの指示語だけのときは、直近1時間以内の画像に限る。昇格した画像の provenance は `origin="image-ledger"`、trust は画像の投稿者の trust にする。
- `image_processor.safe_image_path` は、ATTACHMENT_DIR に加えて台帳のパスも受け付ける。admin（非 restricted）なら台帳内のどれでもよい。restricted なら、そのチャンネルの区画にあって、かつ非 admin が投稿した画像に限る。チャンネルが無ければ拒否する（fail closed）。
- キャプション: 初めて取り込んだときに、バックグラウンドで生成する（ブロックしない。同じファイルの生成は重複させない。同時に走るのは最大8件まで）。Mem0 classify と同じ OAuth クライアントと CLI 互換の body（`cli_messages_create`。今回 content blocks の引数を足した）で Haiku 4.5 に投げる。Anthropic 以外のクライアント（Codex / OpenRouter へのフォールバック）や失敗のときは、WARNING を出してファイル名だけで続ける。

**admin 削除**: `/imgdelete target:` で、そのチャンネルの台帳から画像を消す（admin only、ephemeral）。target は img#短縮 sha / sha256 / メッセージ ID。曖昧な sha 接頭辞は拒否する。

## Consequences:
- 「さっきの写真」に、ターンやセッションをまたいで答えられる。キャプションのおかげで、開き直さなくても何の画像だったかが履歴から分かる。
- ディスクは単調に増える。空きが 5 GiB を切ると新規保存が止まり、WARNING が出る。そのときは容量を増やすか、`IMAGE_LEDGER_RETENTION_DAYS` を設定して GC を有効にするか、`/imgdelete` で消す。
- `scripts/backup_state.sh` は `.state/` を rsync で丸ごと4世代コピーするので、`image_store` も同じディスク上で最大4倍になる。デプロイ前に除外するかどうかを決める必要がある（この PR では変更していない）。
- `IMAGE_LEDGER_INGEST_SCOPE=all` にすると、グループチャンネルで他人の写真もディスクに残る。既定は admin のみ。
- 再エンコードで ICC プロファイルが落ちるので、色がわずかに変わることがある。アニメーション GIF は RGBA フレームで保存し直す。
- キャプション1件あたり Haiku の呼び出しが1回増える（画像1枚につき1回、同じ画像は共有）。
- P4（R2 ミラー）は未実装。`image_store` は R2 の state-sync から除外してある。
- 全体は `IMAGE_LEDGER_ENABLED=false` で止められる。キャプションだけは `IMAGE_CAPTION_ENABLED=false` で止められる。
