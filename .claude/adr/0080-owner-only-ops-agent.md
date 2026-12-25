# ADR-0080: 任意の作業は、所有者の発言を自分で確かめる別の作業係に任せる

## Status: accepted

## Context:
所有者は、Discord の自由な言葉で任意の作業（sudo を含む）を頼みたい。bot 本体の sudo を開けると、bot のシェルを使える admin 全員が root になる。bot のプロセスと admin のシェルは同じ uid なので、bot が持つ鍵や「この人は所有者」という申告は証明にならない。

## Decision:
- 別のサービス `infra/kanae-ops/runner.py` が Claude Code を1件ずつ動かす。bot 本体の `NoNewPrivileges` は変えない。
- bot が渡すのはチャンネルと発言の ID と補足だけ。runner は Discord API から発言を取り直し、投稿者が `OPS_OWNER_ID`、30分以内、未使用、bot や webhook でないことを確かめる。指示として扱うのは取り直した本文だけで、補足や引用は参考情報として渡す。
- 道具 `OpsTask` は `KANAE_OPS_ALLOWED_USER_IDS`（空なら `NATURE_REMO_ALLOWED_USER_IDS`）にだけ広告する。
- 権限モードは `auto`。サーバーにある `~/.claude/settings.json` の deny と hook も効く。元に戻せない操作や公開の操作は、頼まれていなければ質問で止まるよう指示する。
- 会話はチャンネルごとに12時間まで続きから再開する。上限は1件1時間、メモリ1500M、待ち3件。

## Consequences:
- 所有者の Discord アカウントが乗っ取られると、サーバーの root を取られる。アカウントの2段階認証が前提になる。
- `ubuntu` は docker グループに入っていて、bot のシェルからも docker に届く。つまり bot の admin は、この変更の前から root 相当。この変更はそれを広げないが、塞ぎもしない。
- 作業係の返事は依頼されたチャンネルに出る。秘密を書かないことは指示で守っていて、仕組みでは強制していない。
- `runner.py` は自動デプロイの対象外。変えたら手で置いて `kanae-ops` を再起動する。
