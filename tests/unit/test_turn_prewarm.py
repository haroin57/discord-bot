"""MCP selection + replay load prewarmed while recall runs (#151 A4)."""

from __future__ import annotations

import asyncio
import gc
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from services import turn_prewarm

CHANNEL = 111
USER = 222


class Prepare:
    """Fake ``_prepare_mcp_and_replay`` that records its calls."""

    def __init__(self, result=None, *, error: Exception | None = None,
                 block: asyncio.Event | None = None) -> None:
        self.result = result if result is not None else ({"mem0": {}}, None)
        self.error = error
        self.block = block
        self.calls: list[tuple] = []
        self.cancelled = False

    async def __call__(self, raw_user_text, channel_id, user_id):
        self.calls.append((raw_user_text, channel_id, user_id))
        try:
            if self.block is not None:
                await self.block.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        if self.error is not None:
            raise self.error
        return self.result


def _tracker():
    tasks: list[asyncio.Task] = []

    def track(coro, *, name=None):
        task = asyncio.create_task(coro, name=name)
        tasks.append(task)
        return task

    return track, tasks


@pytest.fixture(autouse=True)
def _flag_default(monkeypatch):
    monkeypatch.delenv("TURN_PREWARM_ENABLED", raising=False)


def _start(prepare, *, raw="hello", track=None):
    track = track or _tracker()[0]
    return turn_prewarm.start(
        raw_user_text=raw, channel_id=CHANNEL, user_id=USER,
        track_task=track, prepare=prepare,
    )


@pytest.mark.asyncio
async def test_prewarmed_result_is_consumed_exactly_once():
    prewarmed = Prepare(({"web": {}}, (["row"], "a", "b")))
    inline = Prepare(({"inline": {}}, None))
    token = _start(prewarmed)
    try:
        first = await turn_prewarm.take_or_run(inline, "hello", CHANNEL, USER)
        assert first == ({"web": {}}, (["row"], "a", "b"))
        assert inline.calls == []
        second = await turn_prewarm.take_or_run(inline, "hello", CHANNEL, USER)
        assert second == ({"inline": {}}, None)
        assert len(prewarmed.calls) == 1 and len(inline.calls) == 1
    finally:
        await turn_prewarm.finish(token)


@pytest.mark.asyncio
async def test_key_mismatch_cancels_the_prewarm_and_runs_inline():
    block = asyncio.Event()
    prewarmed = Prepare(block=block)
    inline = Prepare(({"inline": {}}, None))
    token = _start(prewarmed, raw="hello")
    state = turn_prewarm.current_turn_prewarm.get()
    await asyncio.sleep(0)
    try:
        result = await turn_prewarm.take_or_run(inline, "edited text", CHANNEL, USER)
        assert result == ({"inline": {}}, None)
        assert inline.calls == [("edited text", CHANNEL, USER)]
        await asyncio.gather(state.task, return_exceptions=True)
        assert state.task.cancelled() and prewarmed.cancelled
    finally:
        await turn_prewarm.finish(token)


@pytest.mark.asyncio
async def test_a_different_conversation_policy_is_a_mismatch():
    from services.work_context import current_conversation

    token = _start(Prepare())
    policy_token = current_conversation.set(object())
    try:
        inline = Prepare(({"inline": {}}, None))
        result = await turn_prewarm.take_or_run(inline, "hello", CHANNEL, USER)
        assert result == ({"inline": {}}, None)
    finally:
        current_conversation.reset(policy_token)
        await turn_prewarm.finish(token)


@pytest.mark.asyncio
async def test_finish_cancels_and_drains_and_deactivates():
    prewarmed = Prepare(block=asyncio.Event())
    track, tasks = _tracker()
    token = _start(prewarmed, track=track)
    await asyncio.sleep(0)
    await turn_prewarm.finish(token)
    assert turn_prewarm.current_turn_prewarm.get() is None
    assert all(task.done() for task in tasks)
    assert prewarmed.cancelled
    pending = [
        task for task in asyncio.all_tasks()
        if task is not asyncio.current_task() and not task.done()
    ]
    assert pending == []


@pytest.mark.asyncio
async def test_finish_without_a_prewarm_is_a_no_op():
    await turn_prewarm.finish(None)
    assert turn_prewarm.current_turn_prewarm.get() is None


@pytest.mark.asyncio
async def test_selector_error_propagates_through_the_inline_fallback():
    loop = asyncio.get_running_loop()
    unhandled: list[dict] = []
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: unhandled.append(context))
    try:
        token = _start(Prepare(error=ValueError("prewarm selector")))
        inline = Prepare(error=ValueError("inline selector"))
        with pytest.raises(ValueError, match="inline selector"):
            await turn_prewarm.take_or_run(inline, "hello", CHANNEL, USER)
        assert len(inline.calls) == 1
        await turn_prewarm.finish(token)
        gc.collect()
        await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(previous_handler)
    assert not any("never retrieved" in str(c.get("message")) for c in unhandled)


@pytest.mark.asyncio
async def test_unconsumed_failed_prewarm_logs_no_unretrieved_exception():
    loop = asyncio.get_running_loop()
    unhandled: list[dict] = []
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: unhandled.append(context))
    try:
        track, tasks = _tracker()
        token = _start(Prepare(error=RuntimeError("boom")), track=track)
        await asyncio.wait(tasks)
        turn_prewarm.current_turn_prewarm.reset(token)  # dropped, never consumed
        tasks.clear()
        gc.collect()
        await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(previous_handler)
    assert unhandled == []


@pytest.mark.asyncio
async def test_caller_cancellation_while_waiting_cancels_the_prewarm():
    block = asyncio.Event()
    prewarmed = Prepare(block=block)
    token = _start(prewarmed)
    state = turn_prewarm.current_turn_prewarm.get()
    waiter = asyncio.create_task(
        turn_prewarm.take_or_run(Prepare(), "hello", CHANNEL, USER)
    )
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    await asyncio.gather(state.task, return_exceptions=True)
    assert state.task.cancelled()
    await turn_prewarm.finish(token)


@pytest.mark.asyncio
async def test_flag_off_starts_nothing_and_runs_inline(monkeypatch):
    monkeypatch.setenv("TURN_PREWARM_ENABLED", "0")
    track, tasks = _tracker()
    prewarmed = Prepare()
    assert _start(prewarmed, track=track) is None
    assert tasks == [] and turn_prewarm.current_turn_prewarm.get() is None
    inline = Prepare(({"inline": {}}, None))
    assert await turn_prewarm.take_or_run(inline, "hello", CHANNEL, USER) == (
        {"inline": {}}, None,
    )
    assert prewarmed.calls == [] and len(inline.calls) == 1


@pytest.mark.asyncio
async def test_default_prepare_is_the_one_call_with_tools_uses(monkeypatch):
    from services.claude_api import entry

    patched = Prepare(({"patched": {}}, None))
    monkeypatch.setattr(entry, "_prepare_mcp_and_replay", patched)
    token = turn_prewarm.start(
        raw_user_text="hello", channel_id=CHANNEL, user_id=USER,
        track_task=_tracker()[0],
    )
    try:
        assert await turn_prewarm.take_or_run(
            entry._prepare_mcp_and_replay, "hello", CHANNEL, USER
        ) == ({"patched": {}}, None)
        assert len(patched.calls) == 1
    finally:
        await turn_prewarm.finish(token)


# ---------------------------------------------------------------------------
# Through on_message: the key on_message starts with is the key
# call_with_tools asks for.
# ---------------------------------------------------------------------------


@pytest.fixture
def model_boundary(monkeypatch):
    from unittest.mock import MagicMock, PropertyMock, patch

    from tests._e2e_harness import (
        ADMIN_ID,
        BOT_USER_ID,
        WAKE_KEYWORD,
        ensure_bot_module,
        restore_real_mem0_service,
    )

    restore_real_mem0_service()
    bot = ensure_bot_module()
    bot._channel_semas.clear()
    monkeypatch.setattr("bot.ADMIN_USER_IDS", {ADMIN_ID})
    monkeypatch.setattr("bot.BOT_KEYWORDS", [WAKE_KEYWORD])
    monkeypatch.setattr("bot.BOT_ROLE_IDS", set())
    monkeypatch.setattr("bot.COOLDOWN_SECONDS", 0)
    monkeypatch.setattr("bot.RESTRICTED_COOLDOWN_SECONDS", 0)
    monkeypatch.setattr("bot.RESTRICTED_DAILY_QUOTA", 1000)
    from services import rate_limit

    rate_limit.reset_for_tests()
    monkeypatch.setattr(rate_limit, "COOLDOWN_SECONDS", 0)
    monkeypatch.setattr(rate_limit, "RESTRICTED_COOLDOWN_SECONDS", 0)
    monkeypatch.setattr(rate_limit, "RESTRICTED_DAILY_QUOTA", 1000)
    monkeypatch.setattr("bot.search_memories", AsyncMock(return_value=[]))
    monkeypatch.setattr("bot.add_memories", AsyncMock(return_value=None))
    monkeypatch.setattr("bot.get_http_session", AsyncMock(return_value=MagicMock()))
    monkeypatch.setattr("bot.cleanup_attachments", lambda paths: None)

    from services.claude_api import entry
    from services.session import SessionInfo

    prewarmed = Prepare(({"prewarmed": {}}, None))
    monkeypatch.setattr(entry, "_prepare_mcp_and_replay", prewarmed)
    seen: dict = {}

    async def boundary(prompt, channel_id, sessions, *, raw_user_text="", user_id=None,
                       **_kwargs):
        inline = Prepare(({"inline": {}}, None))
        seen["result"] = await turn_prewarm.take_or_run(
            inline, raw_user_text, channel_id, user_id,
        )
        seen["inline_calls"] = inline.calls
        return ("OK response", SessionInfo(session_id="session-xyz"), False)

    # The real router is the only boundary that consumes a prewarm; stand in
    # for it under both names so the guard in on_message sees "the real one".
    monkeypatch.setattr("bot.call_with_tools", boundary)
    monkeypatch.setattr("bot.call_with_provider", boundary)
    bot_user = MagicMock()
    bot_user.id = BOT_USER_ID
    with patch.object(
        type(bot.bot), "user", new_callable=PropertyMock, return_value=bot_user,
    ):
        yield NS(bot=bot, prewarmed=prewarmed, seen=seen)


@pytest.mark.asyncio
async def test_on_message_prewarm_is_consumed_by_its_own_call(model_boundary):
    from tests._e2e_harness import ADMIN_ID, WAKE_KEYWORD, make_message

    message = make_message(author_id=ADMIN_ID, content=f"{WAKE_KEYWORD} prewarm probe")
    message.remove_reaction = AsyncMock()
    await model_boundary.bot.bot.on_message(message)
    assert model_boundary.seen["result"] == ({"prewarmed": {}}, None)
    assert model_boundary.seen["inline_calls"] == []
    assert len(model_boundary.prewarmed.calls) == 1
    assert turn_prewarm.current_turn_prewarm.get() is None


@pytest.mark.asyncio
async def test_replaced_model_boundary_starts_no_prewarm(model_boundary, monkeypatch):
    from tests._e2e_harness import ADMIN_ID, WAKE_KEYWORD, make_message

    async def other(prompt, channel_id, sessions, **_kwargs):
        from services.session import SessionInfo

        return ("OK response", SessionInfo(session_id="session-xyz"), False)

    monkeypatch.setattr("bot.call_with_tools", other)
    message = make_message(author_id=ADMIN_ID, content=f"{WAKE_KEYWORD} no prewarm")
    message.remove_reaction = AsyncMock()
    await model_boundary.bot.bot.on_message(message)
    assert model_boundary.prewarmed.calls == []
