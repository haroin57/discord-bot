"""Stall warning vs. tool phases (#151): a running tool is not a stream stall.

Production logs showed most ``stream stall`` warnings firing while a tool was
executing; the idle-timeout branch already deferred for in-flight tools, the
warning branch did not.
"""

import asyncio
import logging

import pytest

from services.claude_api.stall import StallWatchdog

_LOGGER = "services.claude_api.stall"


@pytest.fixture
def status_calls(monkeypatch):
    monkeypatch.setattr("services.claude_api.stall.STREAM_STALL_STATUS_ENABLED", True)
    return []


def _messages(caplog, level, needle):
    return [
        r.getMessage() for r in caplog.records
        if r.name == _LOGGER and r.levelno == level and needle in r.getMessage()
    ]


@pytest.mark.asyncio
async def test_no_stall_warning_or_status_while_tool_in_flight(status_calls, caplog):
    async def cb(msg):
        status_calls.append(msg)

    caplog.set_level(logging.INFO, logger=_LOGGER)
    async with StallWatchdog(
        channel_id=111, status_callback=cb,
        stall_threshold_s=0.05, idle_timeout_s=10.0, poll_interval_s=0.02,
    ) as wd:
        wd.tool_begin()
        await asyncio.sleep(0.4)  # many polls past the stall threshold
        assert wd._warned is True
        wd.tool_end()

    assert status_calls == []
    assert _messages(caplog, logging.WARNING, "stream stall") == []
    infos = _messages(caplog, logging.INFO, "tool phase in flight")
    assert len(infos) == 1  # once per idle period, not once per poll
    assert "inflight=1" in infos[0]


@pytest.mark.asyncio
async def test_stall_warning_fires_after_tool_end_when_stream_stays_silent(
    status_calls, caplog,
):
    async def cb(msg):
        status_calls.append(msg)

    caplog.set_level(logging.INFO, logger=_LOGGER)
    async with StallWatchdog(
        channel_id=111, status_callback=cb,
        stall_threshold_s=0.05, idle_timeout_s=10.0, poll_interval_s=0.02,
    ) as wd:
        wd.tool_begin()
        await asyncio.sleep(0.2)
        wd.tool_end()  # heartbeats: _warned is reset for the stream phase
        assert wd._warned is False
        await asyncio.sleep(0.3)

    warnings = _messages(caplog, logging.WARNING, "stream stall")
    assert len(warnings) == 1
    assert "phase=stream" in warnings[0]
    assert "inflight=0" in warnings[0]
    assert "idle_s=" in warnings[0] and "threshold_s=" in warnings[0]
    assert sum("⏳" in c for c in status_calls) == 1
