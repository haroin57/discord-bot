# ADR-0072: 応答時間の計測で見つかった不具合の修正（pacing・stall 警告・replay の行落ちほか）

## Status: accepted

## Context:
#151 で本番の応答時間を 269 ターン分計測した。その過程で、速度とは別に、はっきりした不具合が次の 5 つ見つかった。

- **pacing の誤判定**: API が `status=allowed` を返しているのに、request pacing が 82 回、計 273 秒 sleep していた。`anthropic-ratelimit-unified-fallback-percentage` は 543 回の観測すべてで 0.50 の定数だった。ところが `maybe_wait_before_request` は、この値が 0 より大きいだけで throttle 中とみなし、10 秒の間隔を空けていた。`last_request_at` はプロセス全体で 1 つなので、別チャンネルのリクエストまで待たされていた。
- **ツール実行中の stall 警告**: `stream stall` 警告 24 件のうち 21 件は、ツールの実行中に出ていた。idle timeout の分岐は、実行中のツールがあれば判定を先送りする（ADR-0045）。しかし警告の分岐は先送りしておらず、ユーザーにも「⏳ 応答待ち」が表示されていた。
- **replay の行落ち**: `_tail_jsonl` は `str.splitlines()` で行を分けていた。この関数は U+2028 / U+2029 / U+0085 などでも改行する。行は `ensure_ascii=False` で書いているので、ツール結果にこれらの文字が入っていると、1 行がパースできない 2 つの断片に割れる。その結果、warning が 2 件出て、行は `api_messages` ごと replay から消えていた。また、別タスクが追記している途中の最終行（まだ改行が無い）でも、同じ warning が出ていた。
- **credential の再読込**: 記憶の recall 1 回で、`oauth_manager.init()` が 20〜30 回呼ばれていた（client factory と、worker thread での provider 判定）。1 回ごとに 3 ファイルを読み、INFO ログを 2 行出していた。
- **原因が分からない prompt cache の全書き換え**: 最も忙しいチャンネルでは、約 6 ターンごとに replay の anchor が付け替わり、cache が全部書き直されていた。その理由はログに出ていなかった。

## Decision:
- **A3 pacing**: 判定の基準を `status` にする。
  - `rejected`: fallback > 0 なら 10 秒、0 なら 3 秒の間隔を空ける。
  - `allowed_warning`: 3 秒（従来どおり）。
  - `allowed`: fallback の値にかかわらず待たない。
  - 7 日枠の分岐は、これまで fallback の分岐に隠れていて実際には通っていなかった。今回の変更でそこが通るようになり、新しい sleep が生まれないよう、`status != "allowed"` を条件に加えた。`rejected` と `allowed_warning` は前の分岐で処理されるので、この分岐に来るのは未知の status のときだけになる。
  - `should_block`（fallback >= 0.99 で拒否）は変えていない。
  - `RATELIMIT_PACE_ON_FALLBACK_PCT=1`（既定 `0`）で、従来の判定にそのまま戻せる。
- **B8 stall**: ツールの実行中は、`stream stall` 警告も「応答待ち」の表示も出さない。代わりに、idle 期間ごとに 1 回だけ INFO で `tool phase in flight` を出す。`tool_end()` は heartbeat で `_warned` をリセットするので、ツールが終わった後にストリームが本当に止まれば、従来どおり警告が出る。警告には `phase=stream inflight= idle_s= threshold_s=` を追加した。変えたのはログと表示の文言だけなので、flag は付けていない。
- **C5 replay**: 行を `"\n"` だけで分ける。CRLF の `"\r"` は、行ごとの `strip()` で従来どおり取り除かれる。バッファが改行で終わっていない場合、最終行はパースできなければ DEBUG ログで捨てる（warning は出さない）。改行が無くてもパースできる最終行は、従来どおり読み込む。BOF まで読まなかったときに先頭の断片を捨てる処理は、そのまま残した。
- **C4 init**: `init()` を冪等にする。ファイルを読む前に、3 ファイル（primary の credential、failover の credential、`FAILOVER_STATE_PATH`）それぞれの `(path, mtime_ns, size, inode)` を signature として記録する（ファイルが無ければ missing）。次の条件をすべて満たすときだけ、読み込みを省いて True を返す。
  - signature が前回と同じ
  - SDK の patch が済んでいる
  - active アカウントが前回ロードしたときと同じで、その access token が None でない
  - primary のファイルが存在する
  - 前回のフルロードから 60 秒未満

  それ以外のときは、新しい `threading.Lock` を取ってから従来の処理を行う。`_save_credentials` は `os.replace` で書き換えるので、rotation があると inode と mtime が変わる。そのため、entry.py の 401 retry が呼ぶ `init()` も、兄弟プロセスが行った rotation を拾える。hard-expired で token を捨てた場合と、メモリ上でアカウントを切り替えた場合は、必ずフルロードになる。`OAUTH_INIT_GUARD=0`（既定 `1`）で従来の挙動に戻せる。
- **C1 replay window**:
  - `CLAUDE_API_REPLAY_EXTRA_BYTES`（既定 100000）と `CLAUDE_API_REPLAY_WARM_S`（既定 3600）を config に追加した。不正な値や 0 以下の値は既定値として扱う。
  - anchor の fingerprint が変わったときだけ、INFO で `replay re-anchor` を出す。内容は次のとおり。
    - reason: `first_seen` / `cold` / `anchor_missing` / `rows_exceeded` / `bytes_exceeded` / `no_extra`
    - 行数、extra bytes、上限
  - channel は、sha256 の先頭 8 桁の tag で出す。このモジュールと session.py は、もともと生の channel id をログに出していないため。
  - `select()` の戻り値と、`_anchors` の型・意味は変えていない（旧実装とのランダム差分テストで確認済み）。
- **C11**:
  - `/context` に表示する閾値を、実際の判定に使っている `compact_threshold_tokens()` にした。
  - entry.py の使われていない import を削除した。tool_loop.py にも使われていない import がある。しかし tool_loop.py は release gate の保護 manifest（`docs/2026-07-14-refactor-protected-manifest.sha256`）で hash が固定されているので、この import は残した。
  - 読まれていない設定値 4 つには、そのことを示すコメントを付けた。

## Consequences:
- `status=allowed` の間は、pacing による sleep が無くなる（計測では 269 ターンで 273 秒）。一方、`rejected` で fallback が 0 のときは、これまで無かった 3 秒の間隔が入るようになる。
- ツールが長く走っていても「応答待ち」は表示されない。ツールが本当に止まった場合は、従来どおり `TOOL_CALL_TIMEOUT_S` で検出する。
- U+2028 などを含む行も replay に残るようになり、それに伴う warning も消える。
- `init()` のファイル読み込みと INFO ログは、ファイルが変わらない限り 60 秒に 1 回までになる。理論上は、mtime の分解能の範囲内で、サイズを変えずにファイルを 2 回、その場で書き換えられると、最大 60 秒古い token を使う可能性が残る。ただし、自分で行う書き込みはすべて `os.replace` を使う。
- re-anchor の理由がログに出るようになるので、`CLAUDE_API_REPLAY_*` をどう調整するかを計測に基づいて決められる。
