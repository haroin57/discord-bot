"""scripts/unit_migrate.sh against a temporary unit directory (ADR-0065)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "unit_migrate.sh"


def _env(tmp_path: Path, src: Path, units: Path) -> dict[str, str]:
    log = tmp_path / "systemctl.log"
    fake = tmp_path / "systemctl"
    fake.write_text(f'#!/usr/bin/env bash\necho "$@" >> "{log}"\n')
    fake.chmod(0o755)
    env = os.environ.copy()
    env.update({
        "UNIT_MIGRATE_UNIT_DIR": str(units),
        "UNIT_MIGRATE_SRC_DIR": str(src),
        "UNIT_MIGRATE_SYSTEMCTL": str(fake),
        "UNIT_MIGRATE_OWNER": f"{os.getuid()}:{os.getgid()}",
    })
    return env


def _run(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([str(SCRIPT), *args], env=env, text=True, capture_output=True, check=False)


def _layout(tmp_path: Path) -> tuple[Path, Path]:
    src = tmp_path / "repo"
    (src / "kanae.service.d").mkdir(parents=True)
    (src / "kanae.service").write_text("[Service]\nExecStart=/release/python\n")
    (src / "kanae.service.d" / "50-fast.conf").write_text("[Service]\nWorkingDirectory=/fast\n")
    (src / "new.timer").write_text("[Timer]\nOnCalendar=hourly\n")
    units = tmp_path / "etc"
    (units / "kanae.service.d").mkdir(parents=True)
    (units / "kanae.service").write_text("[Service]\nExecStart=/home/ubuntu/discord-bot/.venv/bin/python\n")
    for name in ("60-perf.conf", "zz-hardening.conf"):
        (units / "kanae.service.d" / name).write_text(f"# {name}\n")
    return src, units


def _snapshot(units: Path) -> dict[str, str]:
    return {
        str(p.relative_to(units)): p.read_text()
        for p in sorted(units.rglob("*")) if p.is_file()
    }


def test_install_then_rollback_restores_the_original_layout(tmp_path):
    src, units = _layout(tmp_path)
    env = _env(tmp_path, src, units)
    before = _snapshot(units)

    result = _run(env, "install", "kanae.service")
    assert result.returncode == 0, result.stderr
    loaded = {p.name for p in (units / "kanae.service.d").glob("*.conf")}
    assert loaded == {"50-fast.conf"}
    assert (units / "kanae.service").read_text() == (src / "kanae.service").read_text()
    assert (units / "kanae.service.pre-130.bak").read_text() == before["kanae.service"]
    assert (units / "kanae.service.d" / "60-perf.conf.pre-130.bak").exists()

    # Running install twice must not back up the repo files as if they were old.
    assert _run(env, "install", "kanae.service").returncode == 0
    assert (units / "kanae.service.pre-130.bak").read_text() == before["kanae.service"]
    assert not (units / "kanae.service.d" / "50-fast.conf.pre-130.bak").exists()

    result = _run(env, "rollback", "kanae.service")
    assert result.returncode == 0, result.stderr
    assert _snapshot(units) == before
    assert "daemon-reload" in (tmp_path / "systemctl.log").read_text()


def test_new_unit_rollback_disables_and_removes_it(tmp_path):
    src, units = _layout(tmp_path)
    env = _env(tmp_path, src, units)
    assert _run(env, "install", "new.timer").returncode == 0
    assert _run(env, "install", "new.timer").returncode == 0
    assert (units / "new.timer").exists()
    assert not (units / "new.timer.pre-130.bak").exists()

    result = _run(env, "rollback", "new.timer")
    assert result.returncode == 0, result.stderr
    assert not (units / "new.timer").exists()
    assert not (units / "new.timer.migrate-130").exists()
    assert "disable --now new.timer" in (tmp_path / "systemctl.log").read_text()


def test_retire_and_restore(tmp_path):
    src, units = _layout(tmp_path)
    env = _env(tmp_path, src, units)
    before = _snapshot(units)

    assert _run(env, "retire", "kanae.service").returncode == 0
    assert not (units / "kanae.service").exists()
    assert not list((units / "kanae.service.d").glob("*.conf"))
    assert "disable --now kanae.service" in (tmp_path / "systemctl.log").read_text()

    assert _run(env, "restore", "kanae.service").returncode == 0
    assert _snapshot(units) == before


def test_rollback_uses_the_record_after_the_release_moved_on(tmp_path):
    src, units = _layout(tmp_path)
    env = _env(tmp_path, src, units)
    before = _snapshot(units)
    assert _run(env, "install", "kanae.service").returncode == 0
    # The next release renames the repo drop-in; rollback must still remove ours.
    (src / "kanae.service.d" / "50-fast.conf").rename(src / "kanae.service.d" / "60-fast.conf")
    assert _run(env, "rollback", "kanae.service").returncode == 0
    assert _snapshot(units) == before


def test_rollback_of_a_unit_never_installed_touches_nothing(tmp_path):
    src, units = _layout(tmp_path)
    env = _env(tmp_path, src, units)
    before = _snapshot(units)
    result = _run(env, "rollback", "kanae.service")
    assert result.returncode != 0
    assert "refusing to guess" in result.stderr
    assert _snapshot(units) == before


def test_install_refuses_to_overwrite_an_existing_backup(tmp_path):
    src, units = _layout(tmp_path)
    env = _env(tmp_path, src, units)
    (units / "kanae.service.pre-130.bak").write_text("older copy\n")
    result = _run(env, "install", "kanae.service")
    assert result.returncode != 0
    assert (units / "kanae.service.pre-130.bak").read_text() == "older copy\n"


def test_daemon_reload_runs_even_when_a_later_unit_fails(tmp_path):
    src, units = _layout(tmp_path)
    env = _env(tmp_path, src, units)
    result = _run(env, "install", "kanae.service", "missing.service")
    assert result.returncode != 0
    assert (units / "kanae.service").read_text() == (src / "kanae.service").read_text()
    assert "daemon-reload" in (tmp_path / "systemctl.log").read_text()


def test_rejects_bad_input(tmp_path):
    src, units = _layout(tmp_path)
    env = _env(tmp_path, src, units)
    assert _run(env, "install", "../etc/passwd").returncode != 0
    assert _run(env, "install", "missing.service").returncode != 0
    assert _run(env, "rollback", "missing.service").returncode != 0
    assert _run(env, "explode", "kanae.service").returncode != 0
