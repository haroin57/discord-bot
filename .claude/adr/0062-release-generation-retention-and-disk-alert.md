# ADR-0062: release generation の保持ポリシーとディスク使用率アラート

## Status: accepted

## Context:
2026-12 時点で `/` の使用率が 89% になった（#123）。`/var/lib/discord-bot-releases/{prod,dev}/generations/<sha>` は deploy のたびに 1 世代（約 1.5G）増えるが、消す仕組みが無かった。`build_release_venv` には「既存の generation は current も rollback 候補も決して消さない」と書かれていて、削除は意図的に入っていなかった。

削除が難しい理由は 3 つある。
1. generation は root 所有で書き込み不可。deploy ユーザー（kanae-deploy）は sudoers で `discord-bot-release-publisher *` しか root で実行できない。
2. `current` 以外にも generation を直接参照するものがある。vi-signal / intervention scheduler の offload drop-in（`/etc/systemd/system/*.service.d/80-offload-oneshot.conf`）は prod の 19ccb84 を `WorkingDirectory` に固定している。
3. `/etc/systemd/system` には deploy ユーザーが読めない 0600 の unit もある（kanae-alarm-vps-*）。

あわせて、ENOSPC で state や Mem0 の SQLite が壊れる前に気づけるよう、ディスク使用率の通知も要る。

## Decision:
**保持ルール**
- 保持数 `N`（既定 2、prod / dev 共通、`AUTO_DEPLOY_RETAIN_GENERATIONS` / `DEPLOY_RETAIN_GENERATIONS` / `PRUNE_RETAIN_GENERATIONS` で変更可）。`current` と、呼び出し側が渡す保護 SHA（deploy 直後の rollback 先）が先に枠を使い、残りの枠は `release.json` の `created_at` が新しい順に埋める（読めなければ mtime）。既定値では prod は current + 直前 1 世代になる。
- systemd の unit / drop-in から `<release_root>/generations/<sha>` として参照されている generation は、常に残し、枠も使わない。
- 削除は「deploy が ready になって activation journal を閉じた後」だけ行う。失敗しても deploy は失敗にしない（WARN を出すだけ）。

**責務の分割**
- 計画: `scripts/release_retention.py plan`（stdlib のみ、読み取り専用）。deploy ユーザーで動く。読めない unit は WARN を出して飛ばす。
- 削除: root 所有の publisher に `prune <sha> <release_root> <owner_uid>` を追加する。publisher は checkout のコードを実行せず、自分で次を確認する。release root が allowlist に入っていること、SHA が 40 桁の hex であること、所有者、current ではないこと、root 権限で `grep -R` した unit dir（`/etc/systemd/system` `/run/systemd/system` `/usr/local/lib/systemd/system` `/usr/lib/systemd/system`）のどこからも参照されていないこと。読めないファイルや壊れた symlink があれば参照ありとみなす（fail closed）。さらに、`/proc/*/{cwd,exe,root}` と `/proc/*/maps` を走査して、対象の generation の配下を使っている live process が1つでもあれば拒否する。deploy 後に restart されなかった consumer の足元を消さないためで、root で読めない process があればこれも拒否する。計画は助言にすぎず、安全規則の最終判断は root 側で行う。
- 削除は `.<sha>.pruning.<pid>` に rename してから `rm -rf` する。途中で止まっても、SHA 名のまま半分消えた generation は残らない。残骸は次の prune が掃除する。
- dry-run: `AUTO_DEPLOY_PRUNE_DRY_RUN=1` / `DEPLOY_PRUNE_DRY_RUN=1` / `prune_release_generations.sh <env> --dry-run`。
- deploy 以外での適用（今たまっている分の解消）には `scripts/prune_release_generations.sh prod|dev [--dry-run]` を使う。deploy と同じ flock を取り、activation journal があれば拒否し、`rollback.pin` の `target_sha` は保護する。

**ディスク監視**
- `scripts/disk_usage_alert.py` を `/etc/cron.d/discord-bot-disk-alert` から root で 10 分ごとに動かす。実行するのは、root 所有で不変の prod release 内のファイル（`/var/lib/discord-bot-releases/prod/current/src/scripts/disk_usage_alert.py`）で、変更可能な checkout（`/home/ubuntu/discord-bot`）は参照しない。通知先は `/etc/discord-bot/credentials/deploy.env` の `*WEBHOOK_URL`（auto_deploy の通知と同じ ops チャンネル）。`DISK_ALERT_ENV_FILE` / `DISK_ALERT_WEBHOOK_URL` で上書きできる。credentials dir が 0700 root なので、root で動かす必要がある。
- 出力は捨てずに `systemd-cat -t disk-usage-alert` で journald に送る。毎回 1 行出すので、監視そのものが止まっていても `journalctl -t disk-usage-alert` で気づける。webhook が無いときは exit 2 にする。
- 85% を初めて超えたら即通知する。超えている間は 6 時間に 1 回まで。95% を初めて超えたときは cooldown を無視して 1 回通知する。82% を下回ったら回復通知を 1 回出す（3pt のヒステリシス）。状態は送信が成功したときだけ進める。

## Consequences:
- 既定値で次の deploy 以降、prod / dev とも 2 世代 + unit が固定している世代までしか残らない。今の構成では約 3.0G 減る見込み。一部の generation は hardlink で中身を共有しているので、`du` で見た合計よりは減りが小さい。
- 古い generation に rollback する場合、rollback runner は `build_release_venv` で generation を作り直すので、消えていても復旧できる（時間はかかる）。
- インストール済みの publisher（`/usr/local/libexec/discord-bot-release-publisher`）を更新するまで、prune は「publisher has no prune command」の WARN を出すだけで何もしない。更新は root の手作業。
- release gate の snapshot（`/var/lib/discord-bot-backup/release-gate-root`、prod deploy ごとに約 390M）にも保持ポリシーが無い。root の snapshot 実装側の変更になるので、このADRの範囲外として別 issue に回す。
