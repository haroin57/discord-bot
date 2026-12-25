# ADR-0079: Discord からのマイクラサーバー操作は、専用の窓口（unix socket）に限る

## Status: accepted

## Context:
bot からマイクラサーバー（同じホストの `minecraft.service`）を操作したい。bot は `NoNewPrivileges` で sudo を使えず、サーバーのフォルダもコンソールの FIFO も `minecraft` ユーザー専用。bot に sudo やコンソール全体を渡すと、発言1つで op の付与やサーバーの破壊までできてしまう。

## Decision:
- `infra/minecraft-gate/gate.py`（標準ライブラリだけ、`minecraft` ユーザー、unix socket）を窓口にする。許可する操作は窓口側の正規表現の許可リストで決め、一致しないものは全部断る。
- すぐ実行: list / time / weather / gamerule / gamemode / tp / give / whitelist add・list、状態とログの参照（IP は伏せる）。
- 確認つき: fill / setblock / kick、`server.properties` の決まった項目、再起動。窓口は番号を返すだけで、実行しない。
- 渡さない: op / ban / stop / whitelist off / プラグイン / 任意のファイルやシェル。
- 確認は `on_message` が `実行 <番号>` を直接処理する（`services/minecraft_gate.py`）。モデルは通らない。鍵は2本あり、モデルが使うツール（`mcp_minecraft_server.py`）には呼び出し用だけを渡す。番号は10分・1回限りで、5回間違えると確認待ちを全部捨てる。
- 再起動は、窓口が目印のファイルを置き、root の path unit がそれを見て `systemctl restart minecraft` だけを行う。
- 使えるのは `MINECRAFT_ALLOWED_USER_IDS`（空なら `NATURE_REMO_ALLOWED_USER_IDS`）の人だけ。鍵が無い環境ではツール自体が出ない。

## Consequences:
- `gate.py` は自動デプロイの対象外。変えたら手で `/opt/minecraft/botgate/` に置き、`minecraft-gate` を再起動する。
- 鍵は bot のプロセスの環境変数にある。bot のシェルを使える他の admin が、同じ uid から読み出す余地は残る（ほかの資格情報と同じ）。確認の仕組みが防ぐのは、モデルの早合点や、ゲーム内の発言による誘導で、悪意のある admin ではない。
- `fill` / `setblock` に undo は無い。`server.properties` は変更のたびに `/var/lib/minecraft-gate/` へ控えを取る。
