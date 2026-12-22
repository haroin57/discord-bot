# ADR-0060: 実行して終わる subprocess は subprocess_runner に一本化する

## Status: accepted

## Context:
issue #124。次の4か所の subprocess は、timeout や cancel（`/abort`）のときに子プロセスを kill / reap していなかった。

- Grep tool の `rg`（`services/claude_api/tools.py`）: `wait_for(communicate(), 30)` で待つだけ。止まったあとも `rg` が走り続けていた
- free-code の `!`cmd`` の shell（`services/free_code_bridge.py`、および基底の `free_code_commands/runtime.py` にあった同じコード）: kill するのが `/bin/sh` の leader だけだった。パイプラインの子プロセスが残り、`wait()` も呼ばないので zombie も残っていた。例外はログを出さずに `str(exc)` を返していた
- scheduler（`intervention_scheduler` / `vi_signal_scheduler`）: `communicate()` に timeout が無かった。oneshot の `--once` 実行は systemd の `TimeoutStartSec=180/480` で止まるが、daemon モードでは 1 回 hang すると以後の tick がすべて止まっていた

process group ごと kill して reap する共通の helper（`subprocess_runner.run_subprocess`）はすでにあったが、各所で個別に書かれていて使われていなかった。

`run_subprocess` に寄せる前に、runner 自体にレースがあることも見つかった。`spawn_process` は起動直後に `/proc/<pid>/stat` を読み、PID の再利用を防ぐための fence（starttime）を取る。しかし `create_subprocess_exec` の内部で pipe の接続を待っている間に、asyncio の child watcher がすでに終了した leader を reap することがある。その場合は fence を取れずに `ProcessOwnershipError` になる。`true` を 300 回起動して試すと、8 回この例外で落ちた。小さいツリーの `rg` や `git rev-parse` のようにすぐ終わるコマンドで発生する。

## Decision:
- 実行して終わる subprocess は `services.claude_api.subprocess_runner.run_subprocess` を通す。これにより、子プロセスは `start_new_session=True` の専用セッションで起動される。timeout か cancel のときは `killpg(SIGTERM)` → 猶予 → `SIGKILL` → reap の順で process group ごと片付ける。`CancelledError` は後片付けが終わってから再送出する
  - shell が必要な箇所は `["/bin/sh", "-c", command]` で起動する（`create_subprocess_shell` と同じ動作）。runner に shell モードは足さない
  - env について。`rg` には `build_allowlisted_env()` を渡す。free-code の shell と scheduler は、今までどおり全 env（`os.environ.copy()`）を引き継ぐ。git や gh の認証、通知用の token が必要なため
- timeout の値
  - Grep: `GREP_TIMEOUT_S = 30`（従来値のまま）。時間切れのときは、メッセージ付きの `TimeoutError` を送出する
  - free-code の shell: `SHELL_TIMEOUT_S = 30`（従来値のまま）。時間切れのときは、従来どおり `interrupted=True` を返す
  - intervention: `CHECK_TIMEOUT_S = 150`。oneshot の `TimeoutStartSec=180` より短くする
  - VI: `VI_CHECK_TIMEOUT_S = 300` と `FWD_RECORD_TIMEOUT_S = 150`。1 サイクル（2本を順に実行）の合計が 450 秒で、`TimeoutStartSec=480` に収まる
  - scheduler の時間切れは例外にしない。ERROR ログとログファイルに記録して、終了コード 124（coreutils の `timeout(1)` と同じ）を返す。daemon はそのまま次の tick へ進む
- runner の fence のレース: procfs を読む前に leader が reap されていた場合は、`await process.wait()` で終了コードを回収する。そのうえで generation が `_REAPED_BEFORE_FENCE` の fence を登録する。この fence で signal を送ってよいのは、pgid == sid == pid（`start_new_session` によりそうなっている）のまま残っている group のメンバーだけになる。kernel は pgid / sid として使われている pid を再利用しないので、これらのメンバーは自分の子孫だと言える。同じ pid の leader が生きている場合は PID の再利用とみなし、何もしない（fail closed）
- CI のガード: `scripts/check_subprocess_spawn.py` を追加し、`lint.yml` から実行する。production コード（`tests/` は対象外）で `create_subprocess_exec` / `create_subprocess_shell` を直接参照していたら fail させる。例外は「ファイル + 関数」単位の allow-list で、次の3つだけにする
  - runner 自身の `spawn_process`
  - Bash tool（`_tool_bash`）。部分的な出力を返す必要があり、process group の後片付けも自前で行っている
  - 常駐するレンダリング daemon（`BrowserDaemon._ensure_process`）。実行して終わるプロセスではない
  allow-list のエントリーのうち、もう使われていないものも fail にする

## Consequences:
- Grep / free-code の shell / scheduler は、timeout や cancel のあとに子プロセスも zombie も残さない。integration テスト `tests/integration/test_subprocess_reap.py` で、実プロセスの process group が空になることを確認している
- すぐ終わるコマンドが `ProcessOwnershipError` で落ちることがなくなる。これは run_subprocess を使う既存の CLI 呼び出し（`_cli_runner`）にも効く
- 時間切れになった scheduler の stdout / stderr は捨てられ、ログには「timed out」だけが残る
- `run_subprocess` は呼び出しのたびに procfs を走査する（数 ms）。Grep 1 回あたりのオーバーヘッドとしては許容範囲
- `rg` には allow-list に入っていない env（`RIPGREP_CONFIG_PATH` など）が渡らなくなる
- 新しく subprocess を書くときは runner を使うことが CI で強制される。例外を足すときは、allow-list にコメント付きで追加し、レビューで理由を確認する
