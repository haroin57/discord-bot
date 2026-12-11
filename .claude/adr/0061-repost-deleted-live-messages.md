# ADR-0061: 編集中の自分のメッセージが消えたら送り直す（NotFound 限定・上限 2 回）

## Status: accepted

## Context

かなえはターン中、本文の下書き・スピナー・計画/メモのプレビュー・ツール通知を
「送ってから edit し続ける」形で表示している。生成の途中でこれらが削除されると
（2026-12-11 rid=f639da7f ではかなえ自身の bulk-delete が生成中の下書きを巻き込んだ）、
以降の `edit` は `NotFound`（10008 Unknown Message）で失敗する。

- `_draft_live` は `HTTPException` を `pass` していたので、**返答本文が丸ごと消え、ログも残らなかった**
- `publish` は `live_sent_any` だけを見て `body_delivered=True` にしていたので、取りこぼしとして扱われなかった
- スピナー（`_write_status`）は削除済みのメッセージを指したままになり、終了メッセージも届かなかった
- 一方で `flush_tool_notice` / `scratch_stream_preview` / `plan_stream_preview` は個別に送り直す実装を持っていた

## Decision

1. **共通ヘルパー `utils/discord_edit.edit_or_repost`** に寄せる。
   - 送り直すのは `NotFound` のときだけ。403 / 429 / 5xx は送り直さない（権限エラーのループやスパムを防ぐ）。ただし rid と message_id を付けて必ず WARNING を出す
   - 送り直したときも WARNING（`edit target X gone (10008), re-posted as Y`）
   - 戻り値: 成功なら `msg` そのもの、送り直したら新しい Message、届かなければ `None`。呼び出し側は `result is not msg` で参照を差し替える
2. **上限は「1 論理メッセージ・1 ターンあたり 2 回」**（`RepostBudget`）。回数は message id の系譜で数える（A→B と送り直したら B が A の回数を引き継ぐ）。上限に達したら、その系譜は放棄して WARNING を 1 回だけ出す。以降の edit は HTTP を投げずに `None` を返す。budget はターンごとのオブジェクト（StatusController / LiveRenderer / claude_tag の anchor）が持つので、**終わったターンのメッセージは対象にならない**
3. **下書きは順序を保つ**: チャンク i が消えていたら i を末尾に送り直し、続けて i+1 以降も送り直してから古いコピーを消す（すでに無ければ無視する）。`delivery_message_ids` では i を同じ位置で差し替え、i+1 以降は入れ替える
4. **確定時の存在確認**: 内容が変わらないチャンクは edit されないので、削除に気づけない。`_finalize_text` では、そうしたチャンクについてだけ `fetch_message`（GET なので "(edited)" は付かない）で存在を確認する
5. **配信状態**: `LiveRenderer.final_delivered` は「最終描画が完了し、確定した部品（凍結した本文チャンク・画像ブロック）が 1 つも欠けていない」ことを表す。False なら `publish` は `body_delivered=False` に戻し、非ストリームの送信経路で本文全体をもう一度送る。これが成功すれば `body_delivered=True` になる。失敗すれば False のまま例外が上に伝わり、既存のエラー経路で扱われる
6. **スピナー**: NotFound なら `status_msg` を差し替える（終了メッセージ `edit_final` も同じ経路）。上限に達したら `status_msg=None` にして黙って終える。送り直しは `channel.send` で行い、元のユーザー発言への reply にはしない（その発言が消えていても失敗しないようにするため）
7. **予防**: `!purge` / `!purge-since` / `!purge-from` は、実行中のターンが持つ message id（`RuntimeResources.live_message_ids()` → `LiveRenderer.held_message_ids()`）を削除対象から外す

## Consequences

- 生成中に下書きやスピナーが消されても、本文と終了メッセージは正しい順序で届く
- 上限で放棄した場合や最終描画が欠けた場合は、publish のフォールバックで本文全体がもう一度届く。1 回きりで上限もある。一部が重複して見えることはあるが、本文が消えるよりよい
- outbox の receipt は追記のみなので、送り直す前の古い message id も残る（その message は存在しないが、照合で問題にはならない）
- かなえがツール呼び出し（Bash から Discord API を直接叩く等）で一括削除する経路はコード上に存在しない。このため 7 の除外は `!purge` 系にしか効かない。ツール経由の削除で生成中の下書きが消えても、1〜6 で回復する
- `services/deep_research/discord_adapter.py` は #101 で撤去済みなので対象外
