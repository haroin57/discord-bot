#!/usr/bin/env python3
"""disk_usage_alert.py — warn the ops Discord channel before / fills up (#123).

ENOSPC corrupts state files and the Mem0 SQLite before anyone notices, so this
cron job alerts while there is still room to clean up. It runs as root from
the immutable prod release (deploy/cron/disk-usage-alert.cron) and posts to
the deploy/ops webhook in /etc/discord-bot/credentials/deploy.env
(DISK_ALERT_ENV_FILE or DISK_ALERT_WEBHOOK_URL override it). State lives in
$XDG_STATE_HOME/discord-bot; a cooldown keeps it from spamming. Every run
prints one line so journald shows the monitor is alive.

Alert policy (all thresholds are Use% as printed by ``df``):
- first crossing of DISK_ALERT_THRESHOLD_PCT (85) alerts immediately;
- while still above it, repeat at most once per DISK_ALERT_COOLDOWN_S (6h);
- first crossing of DISK_ALERT_CRITICAL_PCT (95) bypasses the cooldown once;
- one recovery notice when usage drops below threshold - hysteresis (3pt),
  so hovering around the threshold does not flap.
State advances only after a successful POST, so a webhook outage retries on
the next run instead of silently swallowing the alert.

Usage: disk_usage_alert.py [--test | --dry-run]   (cron: every 10 minutes)
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import shutil
import socket
import sys
import time
import urllib.request

DEFAULT_ENV_FILE = "/etc/discord-bot/credentials/deploy.env"


@dataclass(frozen=True)
class Policy:
    threshold: int = 85
    critical: int = 95
    hysteresis: int = 3
    cooldown_s: int = 6 * 3600


@dataclass(frozen=True)
class Decision:
    kind: str  # "alert" | "critical" | "repeat" | "recovered" | "none"
    state: dict[str, object] | None  # state to persist after a successful send


def usage_pct(used: int, free: int) -> int:
    """Use% exactly as df prints it: used / (used + available), rounded up."""
    total = used + free
    return math.ceil(used * 100 / total) if total else 0


def decide(pct: int, now: float, state: dict[str, object], policy: Policy) -> Decision:
    alerting = bool(state.get("alerting"))
    level = state.get("level", "warn")
    last_raw = state.get("last_alert_ts")
    last = float(last_raw) if isinstance(last_raw, (int, float)) else 0.0
    if pct >= policy.threshold:
        new_level = "critical" if pct >= policy.critical else "warn"
        new_state: dict[str, object] = {
            "alerting": True,
            "level": new_level,
            "last_alert_ts": now,
            "last_pct": pct,
        }
        if not alerting:
            return Decision("critical" if new_level == "critical" else "alert", new_state)
        if new_level == "critical" and level != "critical":
            return Decision("critical", new_state)
        if now - last >= policy.cooldown_s:
            return Decision("repeat", new_state)
        return Decision("none", None)
    if alerting and pct < policy.threshold - policy.hysteresis:
        return Decision("recovered", {"alerting": False, "last_recovered_ts": now})
    return Decision("none", None)


def format_message(
    kind: str, pct: int, *, used: int, total: int, free: int, path: str, policy: Policy
) -> str:
    gib = 1024 ** 3
    host = socket.gethostname()
    detail = f"{path} {pct}% 使用 ({used / gib:.1f}G / {total / gib:.1f}G, 空き {free / gib:.1f}G)"
    if kind == "recovered":
        return f"✅ ディスク使用率が回復しました ({host})\n{detail}"
    head = {
        "alert": f"⚠️ ディスク使用率が {policy.threshold}% を超えました",
        "repeat": f"⚠️ ディスク使用率がまだ {policy.threshold}% 超です",
        "critical": f"🚨 ディスク使用率が {policy.critical}% を超えました (ENOSPC 間近)",
    }[kind]
    return (
        f"{head} ({host})\n{detail}\n"
        "内訳: `sudo du -xh --max-depth=1 / | sort -h | tail`、"
        "release 世代: `sudo scripts/prune_release_generations.sh prod --dry-run`"
    )


def load_state(path: Path) -> dict[str, object]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def save_state(path: Path, state: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
    os.replace(temporary, path)


def read_webhook(env_file: Path) -> str:
    """First non-comment *WEBHOOK_URL= line (e.g. DEPLOY_NOTIFY_WEBHOOK_URL)."""
    override = os.environ.get("DISK_ALERT_WEBHOOK_URL", "").strip()
    if override:
        return override
    try:
        lines = env_file.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    for line in lines:
        key, sep, value = line.partition("=")
        if sep and key.strip().endswith("WEBHOOK_URL") and not key.lstrip().startswith("#"):
            return value.strip().strip("\"'")
    return ""


def send(webhook: str, content: str) -> bool:
    request = urllib.request.Request(
        webhook,
        data=json.dumps({"content": content}).encode("utf-8"),
        # Discord rejects urllib's default User-Agent.
        headers={"Content-Type": "application/json", "User-Agent": "kanae-ops-disk-alert/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return 200 <= response.status < 300
    except OSError as exc:
        print(f"[disk_alert] webhook POST failed: {exc}", file=sys.stderr)
        return False


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="disk usage alert for the ops channel")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--test", action="store_true", help="send a test message now")
    mode.add_argument("--dry-run", action="store_true", help="print the decision only")
    args = parser.parse_args(argv)

    policy = Policy(
        threshold=_env_int("DISK_ALERT_THRESHOLD_PCT", Policy.threshold),
        critical=_env_int("DISK_ALERT_CRITICAL_PCT", Policy.critical),
        hysteresis=_env_int("DISK_ALERT_HYSTERESIS_PCT", Policy.hysteresis),
        cooldown_s=_env_int("DISK_ALERT_COOLDOWN_S", Policy.cooldown_s),
    )
    path = os.environ.get("DISK_ALERT_PATH", "/")
    state_home = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    state_path = Path(state_home) / "discord-bot" / "disk_alert.json"

    usage = shutil.disk_usage(path)
    pct = usage_pct(usage.used, usage.free)
    if args.test:
        decision = Decision("alert", None)
    else:
        decision = decide(pct, time.time(), load_state(state_path), policy)
    if args.dry_run or decision.kind == "none":
        print(f"[disk_alert] {path} {pct}% -> {decision.kind}")
        return 0

    webhook = read_webhook(Path(os.environ.get("DISK_ALERT_ENV_FILE", DEFAULT_ENV_FILE)))
    if not webhook:
        # Non-zero so a misconfigured monitor is visible in the journal.
        print(f"[disk_alert] no webhook url; {path} {pct}% -> {decision.kind} NOT sent",
              file=sys.stderr)
        return 2
    message = format_message(
        decision.kind, pct, used=usage.used, total=usage.total, free=usage.free,
        path=path, policy=policy,
    )
    if args.test:
        message = f"[疎通テスト] {message}"
    if not send(webhook, message):
        return 1
    if decision.state is not None:
        save_state(state_path, decision.state)
    print(f"[disk_alert] {path} {pct}% -> {decision.kind} (sent)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
