# ADR-0058: CI 失敗通知が届かないときは GitHub issue に退避する（と archive worker を残す判断）

## Status: accepted

## Context:
2026-11-25 以降、kanae-prod / master の CI は `security / audit`（bandit B608 ×3）と `offload`（`workers/archive` の npm audit）でずっと赤かった (#118)。CI の失敗は `notify-ci-failure.yml` が Discord webhook に流す設計だったが、`DISCORD_WEBHOOK_MASTER(_2)` の webhook が削除されて 404 を返しており、notify の workflow が赤くなるだけで誰にも届いていなかった。通知の経路が1本しかなく、その経路の故障を知らせる経路が無かった。

もう1つ、secret が1つも設定されていないときは curl を1回も呼ばずに exit 0 していた。これも「届いていないのに成功」になる。

あわせて、`workers/archive` の npm audit を直す前に、#108（R2 アーカイブ停止）を見て worker 自体を廃止するかを判断する必要があった。

## Decision:
**通知の故障は別経路（GitHub issue）に退避する**
- Discord への送信は secret ごとに HTTP code を見て、2xx 以外は `::error::` を出し、`DISCORD_WEBHOOK_MASTER=404` のような「secret 名=code」を job output に残す。step は非 0 で落とす（黙って成功にしない）。secret が1つも無い場合も失敗扱いにする。webhook の URL はログに出さない。
- `notify` job が failure になったら、`fallback-issue` job が GitHub issue を開くか、既存の issue に追記する。権限はこの job だけに `issues: write` を付ける。workflow 全体は `actions: read` のまま。
- issue は固定タイトル + `creator=github-actions[bot]` で探し、open は1件に集約する。2件目以降の CI 失敗はその issue へのコメントにする。test / lint / security が同じ push で同時に落ちると作成が競合しうるので、作成後に一覧を取り直し、一番番号の小さい issue に寄せて残りを close する（収束型の dedupe）。concurrency group で直列化する案は、待機中の run が後続に置き換えられて通知が消えるので採らなかった。
- issue 本文に、再発行して更新すべき secret 名を書く。webhook を直したら人が close する。

**`workers/archive` は廃止しない**
- #108 は R2 アーカイブを**復旧する**方針で、この worker はその選択肢5（R2 binding を持つ Worker に HTTP で送る transport）そのもの。廃止せず、exact pin の wrangler / miniflare / workers-types を最新の揃った組（20261208）に上げ、sharp の override（セキュリティ下限）を 0.35.6 に上げる。

## Consequences:
- webhook が失効しても、CI の失敗は repo の issue（= watch している人への GitHub 通知）で見える。通知が直るまでは、CI が失敗するたびに同じ issue へコメントが1件増える。
- `workflow_run` の workflow は default branch（master）のファイルで評価される。この変更が効くのは master に入ってから。
- Discord webhook の再発行と secret の更新は、引き続き人手が必要（GitHub Actions から secret は書き換えられない）。
- 収束型の dedupe には、作成直後の issue が list API にまだ出ないという弱い競合が残る。最悪でも open が一時的に2件になり、次の失敗時に古い方へ寄せられる。
