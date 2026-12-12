# ADR-0065: 共有サービス・scheduler・かなえの unit を release generation と repo 管理に移す

## Status: accepted

## Context:
#117 / #130。2026-12-11 に実機を読み取りだけで調べた結果（`systemctl cat/show`、`systemd-analyze cat-config`、`/proc`、journald）。

- `/home/ubuntu/discord-bot` は使われていない branch（`agent/fable-failover-readiness-fix`）の working tree で、未コミットの変更が大量に載っている（スナップショットは edce629、ローカルのみ）。ここから次のものが動いていた。
  - chromadb-server（`.venv/bin/chroma`、`--path .state/mem0_db`）
  - mcp-mem0-shared / mem0-hook-daemon / mcp-second-opinion-shared / mcp-oracle-shared / mcp-inshi-vault-shared（venv のみ）
  - 転送系 3 本
  - refresh-cli-identity 系、kanae-daily-viewer
  - intervention-scheduler（venv だけここから借り、src は generation 19ccb84 を固定）
  - ubuntu の crontab 4 行
- **mcp-mem0-shared が実際に動かしていたコードは、working tree でも kanae-prod でもなかった。** `55-mem0-shared-overlay.conf` が `/var/lib/mem0-shared-overlay/20261020-v1zr-2ffb7ac` の `mcp_mem0_server.py` と `services/mem0/{search,assoc,format}.py` を bind mount していた。この overlay には #102 の allow-list が無く、cross-tenant ガード自体が無い。一方で kanae-prod に無い機能が 3 つあった。
  - plain 検索での retrieval v1
  - 「関連: 」prefix
  - memory ledger による private / case レコードの除外
- **mcp-oracle-shared は `*:8015`（全インターフェース）で listen していた。** unit が supergateway を直接起動していて、loopback 化のパッチ（`infra/supergateway-patches`）が当たっていない。
- **intervention-scheduler.timer は止まっていない。** 30 分ごとに採点が動いている（#106 で止めたのは vi-signal のみ）。`intervention_alert.py` は yfinance / jpholiday を使う。これらは requirements.lock に無く、手で入れた `/home/ubuntu/discord-bot/.venv` にしか入っていない。
- **refresh-cli-identity は毎日失敗していた。** 処理の流れは次のとおりで、どれも意味が無い。
  - 誰も動かしていない working tree の `client.py` を書き換える。
  - pytest は tree の権限エラーで INTERNALERROR になる。
  - 最後に `discord-bot`（2026-11-25 以降は yui）を restart する。
  - OnFailure の通知 script も存在しない（exit 203）。

  CLI identity は kanae-prod で PR として更新されている（fdd1162）。
- かなえ（`discord-bot-kanae-claude`）は 8 枚の drop-in を重ねて `/home/ubuntu/discord-bot-kanae-prod`（kanae-prod の fast-lane tree、`~/kanae-autodeploy.sh` が ff して restart する）から動いていた。EnvironmentFile は今も `/home/ubuntu/discord-bot/.env`。
- `/var/lib/discord-bot-releases/prod/current` は master の f42726d（10-13）のまま。prod autodeploy の timer は 11-25 から止まっている。master は kanae-prod を取り込んでいるが（#99）、kanae-prod への push では test.yml が走らない。prod の release gate は dev の staging receipt を要求する。
- repo の `infra/systemd` / `deploy/systemd` には、専用 UID と ProtectHome を前提にした hardened な unit 案があった。ただし一度も install されておらず、`kanae-bot` と `kanae-deploy` 以外のユーザーは存在しない。

## Decision:
**1. 実行元は release generation、unit は repo 管理**
- `infra/systemd/` を、ホストに入れる unit の唯一の正本にする。1 サービスにつき unit 1 本、drop-in は最大 1 枚。中身は install される全文そのもので、`systemd-analyze cat-config` と完全一致させる。
  - 対象の一覧は `infra/systemd/managed-units.json`。
  - yui / dev / hermes の bot unit は従来どおり `deploy/systemd/` に置く。今回の移行対象ではない。
- コードと venv は `/var/lib/discord-bot-releases/prod/current/{src,venv}` から取る。共有 MCP も bot と同じ generation を使い、専用の channel は作らない。こうすると generation を戻せば共有サービスも一緒に戻る。
- 長く動き続けるもの（chroma、共有 MCP 4 本、mem0-hook、forwarder 3 本、inshi-vault）は、`AUTO_DEPLOY_PROFILE=full` の consumer にして deploy / rollback で restart する。
- timer で起動する oneshot（intervention、mem0 maintenance、memory pressure alert）は毎回 `current` から新しく起動するので、consumer に入れない。
- generation を SHA で固定する unit は置かない。

**2. credentials と state の置き場所**
- credentials は `/etc/discord-bot/credentials/<service>.env`（root 0600）。一覧は `deploy/README.md` の表。
- state は release の外の固定パスに置く。
  - chroma: `/var/lib/kanae-chroma/mem0_db`
  - 共有 Mem0 の SQLite 一式（BM25 / graph / canonical / memory_policy / ingest receipts）: `/var/lib/kanae-mem0/state`。mcp-mem0 / hook / maintenance の 3 本で共有する。
  - その他: `/var/lib/kanae-second-opinion/state`、`/var/lib/kanae-intervention/state`
  - かなえ: 既存の `/var/lib/kanae-claude-state` のまま
- すべて `StateDirectory=` で作るので、所有者は systemd が揃える。

**3. ユーザー（identity）**
- `/home/ubuntu` を必要としないものは ubuntu から外す。
  - chroma: 静的ユーザー `kanae-chroma`。永続データを持つので UID を固定する。
  - forwarder 3 本、intervention、memory pressure alert: `DynamicUser=yes`
- 次のものは今回は ubuntu のまま残す。
  - Mem0（Claude Code が更新する `~/.claude/.credentials.json` を `OAUTH_NO_REFRESH=1` で読む）
  - second-opinion（`~` にある agy / codex の CLI とログイン状態）
  - Oracle（`~/.volta` の node / supergateway / oracle-mcp と、そこへのパッチ）
  - inshi-vault、x-scraper、remote-opencode（コードが repo の外にある）
  - かなえ（admin の代理としてホストを操作する persona）

  `tests/test_operational_gates.py` の `HOME_BOUND_UBUNTU_UNITS` に明示し、この一覧は減らす方向にしか変えない。
- これらの専用 identity 化（`deploy/OPERATIONS_SECURITY.md` の案）は、更新できる OAuth を identity ごとに用意しないと Mem0 の LLM 呼び出しが期限切れで止まる。なので別作業にする。

**4. かなえの unit**
- 8 枚の drop-in を `infra/systemd/discord-bot-kanae-claude.service` 1 本にまとめる。base unit は最終形（release を参照）にする。
- kanae-prod の deploy は今も fast-lane tree（`~/kanae-autodeploy.sh`）で行っている。prod/current は master の release gate を通らないと進まない。なので、かなえだけ暫定 drop-in `50-kanae-prod-fastlane.conf`（WorkingDirectory / ExecStart だけを tree に向ける）を repo 管理で 1 枚置く。drift check はこれを WARN として扱う。
- kanae channel が release generation を publish するようになったら、この drop-in を消す（Follow-ups 参照）。
- `Environment=` のうちコードの既定値と同じものは消した: `PYTHONPATH=`、`OAUTH_PRIMARY_CREDENTIALS_PATH`、`OAUTH_FAILOVER_ENABLED=false`、`WEB_API_HOST=127.0.0.1`、`DEFAULT_LLM_PROVIDER=claude`、`MEM0_QUERY_SINGLEFLIGHT_ENABLED=0`。
  - どのコードも読んでいない `MEM0_HEBBIAN_ENABLED` も消した。
  - `KANAE_BOT_USER_ID` は `.env` と同じ値なので credentials 側だけに残す。
  - judge-lite-off（#110）は `kanae-claude.env` に `DELIB_JUDGE_LITE_ENABLED` を書かないことで実現する（コードの既定値は false）。`EnvironmentFile=/etc/discord-bot/kanae-overrides/judge-lite-off.env` の重ね掛けはやめる。
- 意図して既定値から変えているもの（yui との分離、または rollout の結果）:
  - `WEB_API_PORT` 3004（既定 3002 は yui）
  - `BOT_STATE_DIR`、`MEM0_COLLECTION_NAME`（`kanae_memories_kanae_claude`）、`BOT_ATTACHMENT_DIR` / `MERMAID_OUTPUT_DIR` / `TABLE_RENDERS_DIR` / `MATH_RENDERS_DIR`（`*_kanae_claude`）: yui と state / Mem0 / 一時ファイルを分ける
  - `CODEX_APP_SERVER_ENABLED`、`CLAUDE_TAG_ENABLED`、`R2_ARCHIVE_ENABLED` を false（既定 true）: かなえでは使わない
  - `MEM0_ALPHA_ENABLED` 1、`MEM0_REINFORCE_RANK_MODE` multiplicative、`MEM0_DEDUP_HARD_DROP_ENABLED` 1、`MEM0_RECALL_REINFORCE_ENABLED` 1、`MEM0_BOOST_MODE` actr: 2026-09 の quality、2026-10 の context の rollout
  - `TOOL_HOT_SET_STABLE` 1、`CONTEXT_PREFIX_AUDIT` 1、`CLAUDE_API_REPLAY_EXTRA_ROWS` 40、`MICROCOMPACT_STICKY` 1: token-efficiency r9（2026-10-11）

  yui と dev に影響するので、config の既定値には反映しない。
- `PYTHON_DOTENV_DISABLED=1` にする。tree の `.env`（`/home/ubuntu/discord-bot/.env` への symlink）は読まない。stdio の mem0 子プロセスは、もともと config から明示した env で起動している。

**5. scheduler**
- vi-signal-scheduler は削除する。b0nchichi さんの依頼（#106）で止めたもので、再開の予定も無い。
- intervention-scheduler は prod/current から動く oneshot + timer にする。yfinance / jpholiday は requirements.lock に入れる。soupsieve は pip-audit の指摘があるので 4.1.4 に上げる。

**6. 引退させるもの**（unit は `*.pre-130` に退避して戻せるようにする）
- vi-signal-scheduler
- refresh-cli-identity（timer、failure-notify を含む）: Context のとおり効果が無い。identity は今の運用どおり PR で更新する。そのため `notify_refresh_cli_failure.sh` は取り込まない。
- kanae-daily-viewer: `frontend/` がどこにも無い
- hermes-discord-codex: 11-09 から failed。repo の unit は残し、port を 3005 に移す。
- monthly kanae audit の cron: Discord token を借りるために `discord-bot`（今は yui）を止める作りのまま

**7. WIP（edce629）と overlay から取り込んだもの・捨てたもの**
- 取り込んだもの: `mcp_mem0_server.py` の overlay の 3 機能（retrieval v1 の plain 経路、「関連: 」prefix、memory ledger フィルタ。2 ページ目以降の `list_all` では ledger レコードを重ねない）と、`journal_forward.py` の `JOURNAL_UNIT`（live の env は `discord-bot-kanae-claude` を指している）。
- 捨てたもの:
  - overlay の `_zero_store_reason` と `_EMPTY_REASON_HINTS`。`empty_reason` を出す producer が kanae-prod に無い。失敗は `contracts.add_failure` が報告する。
  - overlay の旧入力検証とエラー文言。kanae-prod の contracts の方が新しく、厳しい。
  - overlay の policy 経由の delete。kanae-prod の allow-list と所有確認の 2 段構えを残す。
  - `services/mem0/{search,format,client}.py` の WIP 差分。v1 / assoc は kanae-prod に入っていて、残りは 7 月の古い形。
  - `auth_backend.py` / `cli_compat.py` の token 計測。
  - `config/__init__.py` の WIP 差分。固定パスに戻すもので、#102 の env 受け渡しを壊す。
  - `apply_cli_identity.py` / `verify_cli_identity.py`。refresh-cli-identity を引退させるため。

**8. 運用チェック**
- `scripts/unit_drift_check.py` を `deploy/cron/unit-drift-check.cron`（root、毎時、#127 と同じ形）で release から実行する。チェック内容は次のとおり。
  - repo と installed の cat-config が一致すること
  - 実行パスと EnvironmentFile の位置
  - 動いているプロセスが current の generation にいること
  - 引退させた unit が残っていないこと
  - `/home/ubuntu/discord-bot` を参照する unit ファイルが残っていないこと
- `--compare-tree /home/ubuntu/discord-bot-kanae-prod` で、release と kanae-prod tree のコードの差を WARN として出す。
- 旧 overlay 用の `overlay-drift.timer`（user unit）は役目を終えるので止める。

## Consequences:
- #102 の allow-list と、kanae-prod の Mem0 契約（入力検証、strict listing、所有確認つき delete、observation tools）が、共有の :8013 でも有効になる。共有デーモンが触れる namespace は先輩の 1 つだけになる。直近 14 日のログで、ほかの user_id を使った呼び出しは無い。
- Oracle は 127.0.0.1 だけで listen するようになる。同じ volta の supergateway を使う papermcp にも、次に restart したときから同じパッチが効く。
- 前提条件: prod/current がこの変更を含む release になっていること。drift check は、含んでいない release を「predates ADR-0065」として FAIL にする。master → dev staging → prod の通常経路で publish する必要があり、そのとき yui（`discord-bot.service`）も同じ generation に上がる。
- 共有サービスは、master に取り込まれて prod に deploy されたコードで動く。kanae-prod に merge しただけでは届かない（かなえ本人は fast lane で届く）。この差は drift check の `tree` 行に出る。
- deploy の profile を `full` にするまで、prod の deploy は yui しか restart しない。その間に `current` が進むと共有サービスは古い generation に残る。drift check がそれを FAIL にするので、restart してから #127 の prune を走らせる。
- かなえを含む ubuntu の unit には、移行時に旧 `.env` の全体をそのまま渡す。今と同じ露出で、悪化はしない。
- /home/ubuntu/discord-bot の working tree は、ここに無い unit と cron から参照されなくなれば archive できる（手順は `deploy/RUNBOOK.md`）。

### Follow-ups
- kanae channel を release 化する: kanae-prod の CI（test.yml の push / pull_request 対象）、release の publish、`~/kanae-autodeploy.sh` の置き換え。そのあと fast-lane drop-in を消し、かなえを consumer（port 3004）に加える。
- ubuntu のまま残した unit の identity 分離と、credentials の最小化（サービスごとに必要な key だけにする）。
- #127 の retention planner でも、`/proc/*/cwd` と `/proc/*/maps` が参照している generation を保護する（drift check が restart 漏れを検出するのとは別の、もう一段の防御）。
- Mem0 state のバックアップ。repo の `deploy/cron/backup-state.cron` と `infra/cron/mem0-backup` は、2026-12-11 時点でどちらも install されていない。中身の `scripts/backup_state.sh` / `backup_mem0.sh` も旧 tree のパスを指している。`/var/lib/kanae-chroma` と `/var/lib/kanae-mem0/state` を対象に、timer として作り直す。
