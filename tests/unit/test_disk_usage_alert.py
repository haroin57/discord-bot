"""Disk usage alert threshold/throttle policy (issue #123)."""

from __future__ import annotations

from collections import namedtuple
import importlib.util
import json
from pathlib import Path
import sys

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "disk_usage_alert.py"


HOUR = 3600.0


@pytest.fixture
def da(monkeypatch):
    spec = importlib.util.spec_from_file_location("disk_usage_alert_test", _SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def run(da, sequence: list[tuple[float, int]]) -> list[str]:
    """Feed (time, pct) samples, persisting state as a successful send would."""
    policy = da.Policy(threshold=85, critical=95, hysteresis=3, cooldown_s=6 * 3600)
    state: dict[str, object] = {}
    kinds = []
    for now, pct in sequence:
        decision = da.decide(pct, now, state, policy)
        kinds.append(decision.kind)
        if decision.state is not None:
            state = decision.state
    return kinds


def test_usage_pct_matches_df_rounding(da):
    # df: 86G used, 11G available -> 89%.
    assert da.usage_pct(86, 11) == 89
    assert da.usage_pct(85, 15) == 85
    assert da.usage_pct(8501, 1499) == 86  # 85.01% rounds up like df
    assert da.usage_pct(0, 0) == 0


def test_below_threshold_never_alerts(da):
    assert run(da, [(0, 50), (HOUR, 84)]) == ["none", "none"]


def test_first_crossing_alerts_then_throttles_until_cooldown(da):
    kinds = run(da, [
        (0, 89),
        (0.5 * HOUR, 89),
        (5.9 * HOUR, 90),
        (6.0 * HOUR, 90),
        (7.0 * HOUR, 90),
    ])
    assert kinds == ["alert", "none", "none", "repeat", "none"]


def test_critical_crossing_bypasses_cooldown_once(da):
    kinds = run(da, [(0, 89), (HOUR, 96), (2 * HOUR, 97), (7 * HOUR, 97)])
    assert kinds == ["alert", "critical", "none", "repeat"]


def test_first_sample_above_critical_is_critical(da):
    assert run(da, [(0, 99)]) == ["critical"]


def test_recovery_needs_hysteresis_and_fires_once(da):
    kinds = run(da, [
        (0, 89),
        (HOUR, 84),   # inside the 82..85 band: stay quiet, still alerting
        (2 * HOUR, 85),  # back above: still inside cooldown
        (3 * HOUR, 81),
        (4 * HOUR, 70),
        (5 * HOUR, 88),  # a new episode alerts immediately
    ])
    assert kinds == ["alert", "none", "none", "recovered", "none", "alert"]


Usage = namedtuple("Usage", "total used free")


@pytest.fixture
def harness(da, tmp_path: Path, monkeypatch):
    sent: list[str] = []
    result = {"ok": True}
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("DISK_ALERT_WEBHOOK_URL", "https://example.invalid/hook")
    monkeypatch.setattr(da.shutil, "disk_usage", lambda _path: Usage(100, 90, 10))

    def fake_send(_webhook: str, content: str) -> bool:
        sent.append(content)
        return result["ok"]

    monkeypatch.setattr(da, "send", fake_send)
    return sent, result, tmp_path / "discord-bot" / "disk_alert.json"


def test_failed_send_does_not_advance_state(da, harness):
    sent, result, state_path = harness
    result["ok"] = False
    assert da.main([]) == 1
    assert not state_path.exists()
    result["ok"] = True
    assert da.main([]) == 0
    assert json.loads(state_path.read_text())["alerting"] is True
    assert da.main([]) == 0  # throttled
    assert len(sent) == 2
    assert "90%" in sent[-1]


def test_dry_run_and_test_modes_do_not_touch_state(da, harness, capsys):
    sent, _result, state_path = harness
    assert da.main(["--dry-run"]) == 0
    assert sent == []
    assert "-> alert" in capsys.readouterr().out
    assert da.main(["--test"]) == 0
    assert sent and sent[0].startswith("[疎通テスト]")
    assert not state_path.exists()


def test_reads_webhook_like_mem_pressure_alert(da, tmp_path: Path, monkeypatch):
    monkeypatch.delenv("DISK_ALERT_WEBHOOK_URL", raising=False)
    env_file = tmp_path / ".env.systemd-forward"
    env_file.write_text("# SYSTEMD_WEBHOOK_URL=old\nSYSTEMD_WEBHOOK_URL='https://h/x'\n")
    assert da.read_webhook(env_file) == "https://h/x"
    assert da.read_webhook(tmp_path / "missing") == ""


def test_missing_webhook_is_visible_not_silent(da, harness, monkeypatch, tmp_path: Path):
    sent, _result, state_path = harness
    monkeypatch.delenv("DISK_ALERT_WEBHOOK_URL")
    monkeypatch.setenv("DISK_ALERT_ENV_FILE", str(tmp_path / "missing.env"))
    assert da.main([]) == 2
    assert sent == [] and not state_path.exists()


def test_runs_from_release_and_credentials_not_a_checkout(da):
    assert da.DEFAULT_ENV_FILE.startswith("/etc/discord-bot/credentials/")
    cron = (_SCRIPT.parents[1] / "deploy/cron/disk-usage-alert.cron").read_text()
    entries = [line for line in cron.splitlines() if line and not line.startswith("#")]
    assert len(entries) == 1
    entry = entries[0]
    assert "/var/lib/discord-bot-releases/prod/current/src/scripts/disk_usage_alert.py" in entry
    assert "/home/ubuntu" not in entry
    assert "/dev/null" not in entry
    assert "systemd-cat -t disk-usage-alert" in entry
