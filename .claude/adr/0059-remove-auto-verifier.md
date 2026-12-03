# ADR-0059: 自動検証（deliberate verifier / judge-lite）を撤去する

## Status: accepted

## Context:
返信の末尾に `-# ⚠️ 自動検証で N 件の未解決指摘があります（最重要: ...）` が付く問題を #109 / #110 で調べた。自動検証は2系統あった。

- **judge-lite**（chat tier、tool を使った400字以上の返信）: Haiku 4.5 の単発呼び出しで、Read は無い。本文を streaming したあとに caveat を追送するだけなので、本文は直らない。12/1 以降の journal では `ok=False` が38件、`ok=True` が7件で、**84%** が「指摘あり」だった。judge が見ているのは今のターンの依頼・返信・evidence digest だけで、会話の履歴を見ていない。そのため、前のターンでユーザーが言った数値などを根拠にした文が「根拠なし」になる誤検知が構造的に出る。
- **deliberate verifier**（deliberate tier）: 送る前に Read 付きのミニループで検証し、指摘があれば1回書き直す。仕組みとしては筋が通っているが、12/2 05:30 以降は一度も動いていなかった。
- どちらも caveat に出すのは件数と1件目の claim の先頭60文字だけで、`problem` と2件目以降は捨てていた。caveat はセッションの transcript が確定したあとに足されるので、かなえ自身の過去ターンにも残らない。次のターンで直すことも反論することもできず、ユーザーに不安を出すだけになっていた（#109）。かなえも毎回 footer の説明に字数を使っていた。

事実の誤りを抑える手段はほかにもある。本体プロンプトで「確かめていないことは確かめていないと書く」運用をしていて、誤りの多くはユーザーに指摘されたその場で訂正している。

## Decision:
#111 の案B を採る。自動検証を2系統とも撤去する。

- `services/claude_api/verifier.py` を削除する（`verify_draft` / `build_revise_prompt` / `build_caveat` / `_VERIFIER_SYSTEM` / `_parse_verdict` / `judge_lite` / `should_run_judge`）。
- Claude 経路（`services/claude_api/entry.py`）と Codex 経路（`services/codex_app_server/deliberation.py`）から、verify → revise ループと judge-lite の caveat 追送を外す。deliberate tier のドラフトはそのまま送る。Codex の `review_chat()` と、verifier 専用だった evidence の Read jail も消す。
- 設定 `DELIB_VERIFIER_ENABLED` / `DELIB_VERIFIER_MODEL` / `DELIB_VERIFIER_MAX_TURNS` / `DELIB_VERIFY_MAX_REVISIONS` / `DELIB_JUDGE_LITE_ENABLED` / `DELIB_JUDGE_MODEL` / `DELIB_JUDGE_MIN_CHARS` を削除する。環境変数に残っていても読まれない。
- 誰も呼ばなくなった `verify_stream_callback` / `verify_finalize_callback`、`ProviderCapability.VERIFY_STREAM` / `VERIFY_FINALIZE`、LiveRenderer の 🔎 検証 プレビューも消す。
- 証拠台帳（`evidence.py`）と蒸留（`distill.py`）は tool loop が使っているので残す。

## Consequences:
- 返信に「自動検証で」footer が付かなくなる。chat tier の長文で Haiku を1回余計に呼ぶコストと、deliberate tier の検証・修正の待ち時間も無くなる。
- 送る前に回答を自動で点検する層が無くなる。事実の誤りは、本体プロンプトの運用とユーザーからの指摘で拾う。もし自動検証を戻すなら、送る前に動くこと、会話の履歴を見ること、指摘の中身を次のターンに残すこと（#109 の案）を前提にする。
- `evidence.EvidenceIndex.digest()` は本番コードから呼ばれなくなる（テストだけが使う）。Codex 経路の evidence index も、記録はするが読む側がいなくなる。どちらも今回は残し、撤去は別に判断する。
- 運用: `/home/ubuntu/discord-bot/.env` の `DELIB_JUDGE_LITE_ENABLED` / `DELIB_VERIFIER_ENABLED`、judge-lite を止めていた systemd drop-in と override env はデプロイ後に消す（PR 本文に手順を書く）。
