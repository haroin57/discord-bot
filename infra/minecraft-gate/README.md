# minecraft-gate

Discord bot からマイクラサーバーを操作する窓口（ADR-0079）。

- `/opt/minecraft/botgate/gate.py`、`/etc/systemd/system/minecraft-gate*.{service,path}` に置く。
- `/etc/minecraft-gate/gate.env`（0600 root）: `GATE_CALL_TOKEN` / `GATE_APPROVE_TOKEN`（それぞれ `openssl rand -hex 32`）
- `/etc/minecraft-gate/bot.env`（0600 root）: 同じ値を `MINECRAFT_GATE_CALL_TOKEN` / `MINECRAFT_GATE_APPROVE_TOKEN` として書き、bot の unit に `EnvironmentFile=` で読ませる。
- 記録: `journalctl -u minecraft-gate`
- 止める: `systemctl disable --now minecraft-gate minecraft-gate-restart.path`
