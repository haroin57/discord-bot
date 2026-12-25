# kanae-ops

所有者だけが Discord から頼める、sudo つきの作業係（ADR-0080）。

- `/opt/kanae-ops/runner.py`（root 所有）、`/etc/systemd/system/kanae-ops.service`
- `/etc/kanae-ops/ops.env`（0600 root）: `DISCORD_TOKEN` と `OPS_OWNER_ID`
- bot の unit に `KANAE_OPS_SOCKET=/run/kanae-ops/ops.sock` を渡すと、道具が所有者にだけ出る
- 作業フォルダ: `/home/ubuntu/kanae-ops-work`（`CLAUDE.md` と `notes/`）
- 記録: `journalctl -u kanae-ops`、作業の全文は `~/.claude/projects/-home-ubuntu-kanae-ops-work/`
- 止める: `systemctl disable --now kanae-ops`
