"""Timeout/cancel must kill and reap the whole process group (issue #124).

Real processes: a fake ``rg`` for the Grep tool, a shell pipeline for the
free-code ``!`cmd``` runner, and a hanging script for the schedulers. Every
spawned leader is recorded so the test can prove that no member of its
process group (pipeline children included) is left behind.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

from services import free_code_bridge, intervention_scheduler, vi_signal_scheduler
from services.claude_api import subprocess_runner
from services.claude_api import tools
from services.claude_api.tools import ToolContext

_DEADLINE_S = 5.0
_POLL_S = 0.02


def _group_members(pgid: int) -> list[int]:
    return [
        identity.pid
        for identity in subprocess_runner._list_process_identities()
        if identity.pgid == pgid
    ]


async def _wait_until(predicate, what: str):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _DEADLINE_S
    while True:
        value = predicate()
        if value:
            return value
        if loop.time() >= deadline:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(_POLL_S)


def _read_pid(path: Path) -> int | None:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    return int(text) if text else None


async def _assert_gone(leaders: list[int], *pids: int | None) -> None:
    assert leaders, "no subprocess was spawned through subprocess_runner"
    for pgid in leaders:
        await _wait_until(lambda: not _group_members(pgid), f"group {pgid} to exit")
    for pid in pids:
        if pid is not None:
            await _wait_until(
                lambda: not Path(f"/proc/{pid}").exists(), f"pid {pid} to exit"
            )


@pytest.fixture
def leaders(monkeypatch) -> list[int]:
    spawned: list[int] = []
    original = subprocess_runner.spawn_process

    async def recording_spawn(*args, **kwargs):
        process = await original(*args, **kwargs)
        spawned.append(process.pid)
        return process

    monkeypatch.setattr(subprocess_runner, "spawn_process", recording_spawn)
    return spawned


@pytest.fixture
def fake_rg(tmp_path, monkeypatch) -> Path:
    """Put an ``rg`` on PATH that backgrounds ``sleep 60`` and waits on it."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    pidfile = tmp_path / "sleep.pid"
    script = bindir / "rg"
    script.write_text(
        f"#!/bin/sh\nsleep 60 &\necho $! > {pidfile}\nwait\n", encoding="utf-8"
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    return pidfile


def _grep_ctx(tmp_path: Path) -> ToolContext:
    return ToolContext(cwd=str(tmp_path), restricted=False, channel_id=0, host_tools=True)


async def test_grep_timeout_reaps_rg_process_group(
    tmp_path, monkeypatch, fake_rg, leaders
):
    monkeypatch.setattr(tools, "GREP_TIMEOUT_S", 0.1)

    with pytest.raises(TimeoutError, match="rg timed out"):
        await tools._tool_grep({"pattern": "x"}, _grep_ctx(tmp_path))

    # The pidfile may not exist if rg was killed before forking sleep; the
    # process-group scan still covers every member either way.
    await _assert_gone(leaders, _read_pid(fake_rg))


async def test_grep_cancel_reaps_rg_process_group(tmp_path, fake_rg, leaders):
    task = asyncio.create_task(
        tools._tool_grep({"pattern": "x"}, _grep_ctx(tmp_path))
    )
    sleep_pid = await _wait_until(lambda: _read_pid(fake_rg), "fake rg child")

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    await _assert_gone(leaders, sleep_pid)


async def test_grep_fast_exit_still_returns_output(tmp_path):
    (tmp_path / "a.txt").write_text("needle\n", encoding="utf-8")
    out = await tools._tool_grep({"pattern": "needle"}, _grep_ctx(tmp_path))
    assert "a.txt" in out


def _pipeline(pidfile: Path) -> str:
    # The sleep sits behind ``| cat``: killing only the /bin/sh leader would
    # leave it running.
    return f"sh -c 'echo $$ > {pidfile}; exec sleep 100' | cat"


async def test_free_code_shell_timeout_reaps_pipeline(tmp_path, monkeypatch, leaders):
    monkeypatch.setattr(free_code_bridge, "SHELL_TIMEOUT_S", 0.1)
    pidfile = tmp_path / "sleep.pid"

    result = await free_code_bridge.run_shell(_pipeline(pidfile), cwd=str(tmp_path))

    assert result.interrupted is True
    assert result.stderr == "command timed out"
    await _assert_gone(leaders, _read_pid(pidfile))


async def test_free_code_shell_cancel_reaps_pipeline(tmp_path, leaders):
    pidfile = tmp_path / "sleep.pid"
    runtime = free_code_bridge.BotCommandRuntime(working_dir=str(tmp_path))
    task = asyncio.create_task(runtime.run_shell(_pipeline(pidfile)))
    sleep_pid = await _wait_until(lambda: _read_pid(pidfile), "pipeline sleep")

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    await _assert_gone(leaders, sleep_pid)


async def test_free_code_shell_logs_unexpected_errors(tmp_path, caplog):
    missing = tmp_path / "missing"

    result = await free_code_bridge.run_shell("true", cwd=str(missing))

    assert result.interrupted is False
    assert result.stderr
    assert "free-code run_shell failed rid=" in caplog.text


def _hanging_script(tmp_path: Path) -> tuple[Path, Path]:
    pidfile = tmp_path / "child.pid"
    script = tmp_path / "hang.py"
    script.write_text(
        "import subprocess, time\n"
        f"child = subprocess.Popen(['sleep', '60'])\n"
        f"open({str(pidfile)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    return script, pidfile


async def test_intervention_check_timeout_is_logged_and_reaped(
    tmp_path, monkeypatch, leaders
):
    script, pidfile = _hanging_script(tmp_path)
    log_file = tmp_path / "intervention_alert.log"
    monkeypatch.setattr(intervention_scheduler, "ALERT_SCRIPT", script)
    monkeypatch.setattr(intervention_scheduler, "VI_PYTHON", Path(sys.executable))
    monkeypatch.setattr(intervention_scheduler, "LOG_FILE", log_file)
    monkeypatch.setattr(intervention_scheduler, "CHECK_TIMEOUT_S", 0.3)

    exit_code = await intervention_scheduler.run_intervention_check()

    assert exit_code == intervention_scheduler.TIMEOUT_EXIT_CODE
    assert "timed out after" in log_file.read_text(encoding="utf-8")
    await _assert_gone(leaders, _read_pid(pidfile))


async def test_vi_script_timeout_returns_timeout_code_and_reaps(tmp_path, leaders):
    script, pidfile = _hanging_script(tmp_path)

    exit_code, stdout, stderr = await vi_signal_scheduler._run_script(
        [sys.executable, str(script)], timeout_s=0.3, label="vi-test"
    )

    assert exit_code == vi_signal_scheduler.TIMEOUT_EXIT_CODE
    assert stdout == ""
    assert "timed out" in stderr
    await _assert_gone(leaders, _read_pid(pidfile))


async def test_run_subprocess_fast_exit_is_not_an_ownership_error():
    # A leader reaped by asyncio's child watcher before the spawn-time procfs
    # read used to raise ProcessOwnershipError (~3% of `true` runs).
    for _ in range(200):
        result = await subprocess_runner.run_subprocess(
            ["true"],
            deadline=subprocess_runner.deadline_after(5),
            env={"PATH": os.environ["PATH"]},
            cwd=None,
            label="fast-exit",
        )
        assert result.returncode == 0


async def test_run_subprocess_reaps_background_child_of_fast_leader():
    pids = []
    for _ in range(20):
        result = await subprocess_runner.run_subprocess(
            ["/bin/sh", "-c", "sleep 30 >/dev/null 2>&1 & echo $!"],
            deadline=subprocess_runner.deadline_after(5),
            env={"PATH": os.environ["PATH"]},
            cwd=None,
            label="fast-leader",
        )
        pids.append(int(result.stdout))
    for pid in pids:
        await _wait_until(lambda: not Path(f"/proc/{pid}").exists(), f"pid {pid}")
