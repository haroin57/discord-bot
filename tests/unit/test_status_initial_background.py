"""Initial status reply, reactions and receipt off the critical path (#151 A7)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import discord
import pytest

import bot_ui


class Replies:
    """``message.reply`` whose first call blocks until ``release`` is set."""

    def __init__(self, *, block_first: bool = True) -> None:
        self.release = asyncio.Event()
        if not block_first:
            self.release.set()
        self.started = asyncio.Event()
        self.posted: list[MagicMock] = []
        self.calls: list[str] = []

    def by_content(self, content: str) -> MagicMock:
        return next(posted for posted in self.posted if posted.content == content)

    async def __call__(self, content=None, **_kwargs):
        index = len(self.calls)
        self.calls.append(content)
        if index == 0:
            self.started.set()
            await self.release.wait()
        posted = MagicMock()
        posted.id = 900 + index
        posted.content = content
        posted.edit = AsyncMock()
        posted.delete = AsyncMock()
        self.posted.append(posted)
        return posted


def _tracker():
    tasks: set[asyncio.Task] = set()

    def track(coro, *, name=None):
        task = asyncio.create_task(coro, name=name)
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return task

    return track, tasks


def _status(replies: Replies):
    track, tasks = _tracker()
    message = SimpleNamespace(reply=replies, channel=SimpleNamespace(send=AsyncMock()))
    return bot_ui.StatusController(message, track_task=track), tasks


async def _until(predicate, *, loops: int = 200) -> None:
    for _ in range(loops):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition not reached")


# ---------------------------------------------------------------------------
# StatusController
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_background_initial_reply_returns_before_discord_answers():
    replies = Replies()
    status, _tasks = _status(replies)
    await status.initial_reply(was_queued=False, background=True)
    await replies.started.wait()
    assert status.status_msg is None
    assert status.has_status_message()
    replies.release.set()
    await status._initial_task
    assert status.status_msg is replies.posted[0]
    await status.close()


@pytest.mark.asyncio
async def test_edit_requested_before_the_reply_resolves_is_applied_after_it():
    replies = Replies()
    status, tasks = _status(replies)
    await status.initial_reply(was_queued=False, background=True)
    await status.update("📨 sending")
    await replies.started.wait()
    await asyncio.sleep(0)
    assert replies.posted == []  # the edit is waiting, not dropped
    replies.release.set()
    await _until(lambda: replies.posted and replies.posted[0].edit.await_count)
    replies.posted[0].edit.assert_awaited_with(content="📨 sending")
    await status.delete_if_alive()
    replies.posted[0].delete.assert_awaited_once()
    await status.close()
    await _until(lambda: not tasks)


@pytest.mark.asyncio
async def test_close_never_cancels_the_reply_and_a_late_one_deletes_itself(monkeypatch):
    monkeypatch.setattr(bot_ui, "INITIAL_REPLY_WAIT_S", 0.01)
    replies = Replies()
    status, _tasks = _status(replies)
    await status.initial_reply(was_queued=False, background=True)
    await replies.started.wait()
    await status.close()
    initial = status._initial_task
    assert initial is not None and not initial.done()
    replies.release.set()
    await initial
    assert not initial.cancelled()
    replies.posted[0].delete.assert_awaited_once()
    assert status.status_msg is None


@pytest.mark.asyncio
async def test_terminal_note_falls_back_to_a_reply_when_the_status_never_lands(monkeypatch):
    monkeypatch.setattr(bot_ui, "INITIAL_REPLY_WAIT_S", 0.01)
    replies = Replies()
    status, _tasks = _status(replies)
    await status.initial_reply(was_queued=False, background=True)
    await replies.started.wait()
    assert status.has_status_message()  # caller picks edit_final
    await status.edit_final("⏹️ 中断しました")
    assert replies.calls[-1] == "⏹️ 中断しました"
    replies.release.set()
    await status._initial_task
    replies.by_content("⏳ 考え中...").delete.assert_awaited_once()  # late spinner gone
    replies.by_content("⏹️ 中断しました").delete.assert_not_awaited()
    await status.close()


@pytest.mark.asyncio
async def test_failed_background_reply_behaves_like_a_failed_awaited_reply():
    async def failing(content=None, **_kwargs):
        raise discord.errors.HTTPException(MagicMock(status=500), "boom")

    status, _tasks = _status(Replies())
    status.message.reply = failing
    await status.initial_reply(was_queued=False, background=True)
    await status._initial_task
    assert status.status_msg is None
    assert status.has_status_message() is False
    await status.edit_final("note")  # no message, no fallback: caller replies
    await status.close()


# ---------------------------------------------------------------------------
# ReactionMarker
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reaction_removal_never_runs_ahead_of_its_add(monkeypatch):
    monkeypatch.setattr(bot_ui, "REACTION_CLEAR_WAIT_S", 0.01)
    order: list[str] = []
    add_release = asyncio.Event()

    async def add_reaction(emoji):
        await add_release.wait()
        order.append(f"add {emoji}")

    async def remove_reaction(emoji, _user):
        order.append(f"remove {emoji}")

    message = SimpleNamespace(add_reaction=add_reaction, remove_reaction=remove_reaction)
    track, tasks = _tracker()
    marker = bot_ui.ReactionMarker(message, spawn=track)
    await marker.add("⏳")
    await marker.swap("⏳", "\U0001f440", object())
    await marker.clear(object())  # bound expires while the add is in flight
    assert order == []
    add_release.set()
    await _until(lambda: not tasks)
    assert order == [
        "add ⏳",
        "remove ⏳",
        "add \U0001f440",
        "remove ⏳",
        "remove \U0001f440",
    ]


@pytest.mark.asyncio
async def test_reaction_http_errors_are_swallowed_in_the_chain():
    async def add_reaction(_emoji):
        raise discord.errors.HTTPException(MagicMock(status=403), "forbidden")

    removed = []

    async def remove_reaction(emoji, _user):
        removed.append(emoji)

    message = SimpleNamespace(add_reaction=add_reaction, remove_reaction=remove_reaction)
    track, tasks = _tracker()
    marker = bot_ui.ReactionMarker(message, spawn=track)
    await marker.add("⏳")
    await marker.clear(object())
    assert removed == ["⏳", "\U0001f440"]
    assert not tasks


@pytest.mark.asyncio
async def test_reaction_marker_without_spawn_awaits_inline():
    message = SimpleNamespace(add_reaction=AsyncMock(), remove_reaction=AsyncMock())
    marker = bot_ui.ReactionMarker(message)
    await marker.add("⏳")
    message.add_reaction.assert_awaited_once_with("⏳")
    await bot_ui.clear_reactions(None, message, "me")
    assert message.remove_reaction.await_count == 2


# ---------------------------------------------------------------------------
# Through on_message
# ---------------------------------------------------------------------------


@pytest.fixture
def harness(monkeypatch):
    from tests._e2e_harness import (
        ADMIN_ID,
        BOT_USER_ID,
        WAKE_KEYWORD,
        CallCapture,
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
    capture = CallCapture()
    monkeypatch.setattr("bot.call_with_tools", capture)
    monkeypatch.setattr("bot.search_memories", AsyncMock(return_value=[]))
    monkeypatch.setattr("bot.add_memories", AsyncMock(return_value=None))
    monkeypatch.setattr("bot.get_http_session", AsyncMock(return_value=MagicMock()))
    monkeypatch.setattr("bot.cleanup_attachments", lambda paths: None)

    recall_started = asyncio.Event()
    original = bot.bot_context.prepare_context

    async def prepare_context(**kwargs):
        recall_started.set()
        return await original(**kwargs)

    monkeypatch.setattr(bot.bot_context, "prepare_context", prepare_context)
    bot_user = MagicMock()
    bot_user.id = BOT_USER_ID
    with patch.object(
        type(bot.bot), "user", new_callable=PropertyMock, return_value=bot_user,
    ):
        yield SimpleNamespace(bot=bot, capture=capture, recall_started=recall_started)


def _turn_message(replies: Replies):
    from tests._e2e_harness import ADMIN_ID, WAKE_KEYWORD, make_message

    message = make_message(author_id=ADMIN_ID, content=f"{WAKE_KEYWORD} hello there")
    message.reply = replies
    message.remove_reaction = AsyncMock()
    return message


@pytest.mark.asyncio
async def test_recall_starts_before_the_status_reply_resolves(harness):
    replies = Replies()
    message = _turn_message(replies)
    turn = asyncio.create_task(harness.bot.bot.on_message(message))
    await asyncio.wait_for(harness.recall_started.wait(), timeout=5)
    assert not replies.release.is_set() and replies.posted == []
    replies.release.set()
    await asyncio.wait_for(turn, timeout=10)
    assert harness.capture.calls
    status_message = replies.posted[0]
    status_message.delete.assert_awaited()  # success path: no orphan spinner
    message.add_reaction.assert_awaited_with("\U0001f440")
    message.remove_reaction.assert_awaited()


@pytest.mark.asyncio
async def test_cancelled_turn_leaves_no_orphan_status(harness, monkeypatch):
    monkeypatch.setattr(bot_ui, "INITIAL_REPLY_WAIT_S", 0.01)
    block = asyncio.Event()

    async def stuck_context(**_kwargs):
        harness.recall_started.set()
        await block.wait()

    monkeypatch.setattr(harness.bot.bot_context, "prepare_context", stuck_context)
    replies = Replies()
    message = _turn_message(replies)
    turn = asyncio.create_task(harness.bot.bot.on_message(message))
    await asyncio.wait_for(harness.recall_started.wait(), timeout=5)
    turn.cancel("user abort")
    await asyncio.wait_for(asyncio.gather(turn, return_exceptions=True), timeout=5)
    assert "⏹️ 中断しました" in replies.calls  # the note still reaches the user
    replies.release.set()
    await _until(lambda: any(p.content == "⏳ 考え中..." for p in replies.posted))
    spinner = replies.by_content("⏳ 考え中...")
    await _until(lambda: spinner.delete.await_count)  # no orphan spinner
    message.remove_reaction.assert_awaited()


@pytest.mark.asyncio
async def test_flag_off_keeps_the_serial_order(harness, monkeypatch):
    monkeypatch.setenv("TURN_ACK_BACKGROUND_ENABLED", "0")
    replies = Replies()
    message = _turn_message(replies)
    turn = asyncio.create_task(harness.bot.bot.on_message(message))
    await asyncio.wait_for(replies.started.wait(), timeout=5)
    for _ in range(50):
        await asyncio.sleep(0)
    assert not harness.recall_started.is_set()
    message.add_reaction.assert_not_awaited()
    replies.release.set()
    await asyncio.wait_for(turn, timeout=10)
    assert harness.recall_started.is_set()
    message.add_reaction.assert_awaited_with("\U0001f440")


@pytest.mark.asyncio
async def test_synchronous_reaction_failure_still_aborts_the_turn(harness):
    from services.job_state import live_jobs

    replies = Replies(block_first=False)
    message = _turn_message(replies)
    message.add_reaction = AsyncMock(side_effect=RuntimeError("reaction failed"))
    with pytest.raises(RuntimeError, match="reaction failed"):
        await harness.bot.bot.on_message(message)
    assert live_jobs(message.channel.id) == []
    assert harness.recall_started.is_set() is False
