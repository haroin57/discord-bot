"""#145: driving many turns through the real on_message pipeline must not
retain memory per turn.

call_with_tools / Mem0 / HTTP are mocked (tests/_e2e_harness.py), so this
covers what the bot-side pipeline keeps between turns: per-channel admission,
session bookkeeping, outbox, background tasks. Growth is measured with
tracemalloc after a warm-up, never with wall-clock or RSS.
"""

from __future__ import annotations

import asyncio
import gc
import tracemalloc
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest

from tests._e2e_harness import (
    ADMIN_ID,
    BOT_USER_ID,
    WAKE_KEYWORD,
    CallCapture,
    drive,
    ensure_bot_module,
    make_channel,
    restore_real_mem0_service,
)

WARMUP_TURNS = 8
MEASURED_TURNS = 40
# ~1 MiB/turn retained would be ~40 MiB here; the pipeline's legitimate
# per-channel state (admission entry, outbox journal row, session row) is a
# few KiB per new channel.
MAX_GROWTH_BYTES = 4 * 1024 * 1024


@pytest.fixture(autouse=True)
def _isolate_bot_state(monkeypatch):
    restore_real_mem0_service()
    bot = ensure_bot_module()
    bot._channel_semas.clear()
    monkeypatch.setattr("bot.ADMIN_USER_IDS", {ADMIN_ID})
    monkeypatch.setattr("bot.BOT_KEYWORDS", [WAKE_KEYWORD])
    monkeypatch.setattr("bot.BOT_ROLE_IDS", set())
    monkeypatch.setattr("bot.COOLDOWN_SECONDS", 0)
    monkeypatch.setattr("bot.RESTRICTED_COOLDOWN_SECONDS", 0)
    try:
        from services import rate_limit as _rl

        _rl.reset_for_tests()
        monkeypatch.setattr(_rl, "COOLDOWN_SECONDS", 0)
        monkeypatch.setattr(_rl, "RESTRICTED_COOLDOWN_SECONDS", 0)
    except ImportError:
        pass
    mock_bot_user = MagicMock()
    mock_bot_user.id = BOT_USER_ID
    patcher = patch.object(
        type(bot.bot), "user", new_callable=PropertyMock, return_value=mock_bot_user
    )
    patcher.start()
    yield
    patcher.stop()
    bot._channel_semas.clear()


@pytest.fixture
def capture(monkeypatch):
    ensure_bot_module()
    cap = CallCapture()
    monkeypatch.setattr("bot.call_with_tools", cap)
    monkeypatch.setattr("bot.search_memories", AsyncMock(return_value=[]))
    monkeypatch.setattr("bot.search_memories_smart", AsyncMock(return_value=[]))
    monkeypatch.setattr("bot.add_memories", AsyncMock(return_value=None))
    monkeypatch.setattr("bot.get_http_session", AsyncMock(return_value=MagicMock()))
    monkeypatch.setattr("bot.cleanup_attachments", lambda paths: None)
    return cap


async def _turn(capture: CallCapture, index: int) -> None:
    # discord.py dispatches every gateway event in its own task; per-turn
    # done-callbacks / context copies hang off that task and die with it.
    res = await asyncio.create_task(
        drive(
            capture,
            author_id=ADMIN_ID,
            content=f"{WAKE_KEYWORD} turn {index} " + "x" * 2000,
            channel=make_channel(channel_id=900_000 + index),
        )
    )
    assert res.reached
    capture.calls.clear()  # the capture itself must not be what grows


async def test_many_turns_do_not_retain_memory(capture):
    for i in range(WARMUP_TURNS):
        await _turn(capture, i)
    was_tracing = tracemalloc.is_tracing()
    if not was_tracing:
        tracemalloc.start(8)
    try:
        gc.collect()
        before = tracemalloc.take_snapshot()
        for i in range(WARMUP_TURNS, WARMUP_TURNS + MEASURED_TURNS):
            await _turn(capture, i)
        gc.collect()
        after = tracemalloc.take_snapshot()
    finally:
        if not was_tracing:
            tracemalloc.stop()
    # Lazily imported modules (and pytest's assertion rewriting of them) are
    # one-off allocations, not per-turn retention.
    imports = (
        tracemalloc.Filter(False, "<frozen importlib._bootstrap>", all_frames=True),
        tracemalloc.Filter(False, "<frozen importlib._bootstrap_external>", all_frames=True),
    )
    after, before = after.filter_traces(imports), before.filter_traces(imports)
    stats = after.compare_to(before, "traceback")
    # Per-turn retention shows up as blocks whose count grows with the turns.
    # One-off resizes of an existing container (a dict or interned-string table
    # crossing a growth threshold) are a single block and are not counted.
    per_turn = [stat for stat in stats if stat.count_diff >= MEASURED_TURNS // 2]
    growth = sum(stat.size_diff for stat in per_turn)
    top = "\n".join(
        f"+{stat.size_diff / 1024:.0f} KiB x{stat.count_diff}: "
        + " <- ".join(f"{f.filename.rsplit('/', 2)[-1]}:{f.lineno}" for f in reversed(stat.traceback))
        for stat in sorted(per_turn, key=lambda s: s.size_diff, reverse=True)[:8]
    )
    assert growth < MAX_GROWTH_BYTES, (
        f"{MEASURED_TURNS} turns retained {growth / 1024:.0f} KiB "
        f"({growth / MEASURED_TURNS / 1024:.1f} KiB/turn); top sites:\n{top}"
    )

