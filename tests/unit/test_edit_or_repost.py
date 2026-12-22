"""#125: a live message deleted mid-turn is re-posted instead of silently lost.

Covers the shared helper (``utils.discord_edit.edit_or_repost``) and every
caller that owns an editable message during a turn: the prose drafts, the
status spinner, the publish fallback, claude_tag's anchor, and the purge
guard that keeps a running turn's messages out of a bulk delete.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

import bot_ui
from bot_commands import prefix as prefix_commands
from bot_pipeline import publish
from bot_pipeline.runtime import RuntimeResources
from services import claude_tag as ct
from services.correlation import set_request_id
from utils.discord_edit import RepostBudget, edit_or_repost


def _http_error(cls, status: int, code: int, text: str):
    response = SimpleNamespace(status=status, reason=text)
    return cls(response, {"code": code, "message": text})


def _not_found():
    return _http_error(discord.errors.NotFound, 404, 10008, "Unknown Message")


def _forbidden():
    return _http_error(discord.errors.Forbidden, 403, 50001, "Missing Access")


def _rate_limited():
    return _http_error(discord.errors.HTTPException, 429, 0, "Too Many Requests")


class FakeChannel:
    """A channel that keeps a timeline so tests can assert visible order."""

    def __init__(self, channel_id: int = 1) -> None:
        self.id = channel_id
        self.timeline: list[FakeMessage] = []
        self._next_id = 1000
        self.send_error: Exception | None = None
        self.send_calls = 0

    async def send(self, content=None, **kwargs):
        self.send_calls += 1
        if self.send_error is not None:
            raise self.send_error
        if content is None:
            content = kwargs.get("content")
        self._next_id += 1
        message = FakeMessage(self, self._next_id, content)
        self.timeline.append(message)
        return message

    async def fetch_message(self, message_id):
        for message in self.timeline:
            if message.id == message_id and not message.deleted:
                return message
        raise _not_found()

    def visible(self) -> list[str]:
        return [m.content for m in self.timeline if not m.deleted]


class FakeMessage:
    def __init__(self, channel: FakeChannel, message_id: int, content=None) -> None:
        self.channel = channel
        self.id = message_id
        self.content = content
        self.deleted = False
        self.edit_error: Exception | None = None
        self.edit_calls = 0

    async def edit(self, **kwargs):
        self.edit_calls += 1
        if self.deleted:
            raise _not_found()
        if self.edit_error is not None:
            raise self.edit_error
        if "content" in kwargs:
            self.content = kwargs["content"]

    async def delete(self):
        if self.deleted:
            raise _not_found()
        self.deleted = True

    async def reply(self, content=None, **kwargs):
        return await self.channel.send(content, **kwargs)


def _user_message(channel: FakeChannel) -> FakeMessage:
    return FakeMessage(channel, 1, "user prompt")


def _track_task(coro, *, name=None):
    return asyncio.ensure_future(coro)


def _split_paragraphs(text, limit, numbered=False):
    return text.split("\n\n")


def _renderer(channel: FakeChannel, *, delivered: list | None = None):
    status = bot_ui.StatusController(_user_message(channel), track_task=_track_task)
    callback = delivered.append if delivered is not None else None
    renderer = bot_ui.LiveRenderer(
        _user_message(channel),
        status,
        track_task=_track_task,
        job=SimpleNamespace(phase=None),
        split_message=_split_paragraphs,
        delivery_callback=callback,
    )
    return renderer, status


# ── edit_or_repost ──────────────────────────────────────────────────────────
class TestEditOrRepost:
    async def test_success_edits_in_place(self):
        channel = FakeChannel()
        msg = await channel.send("old")

        result = await edit_or_repost(msg, channel=channel, content="new")

        assert result is msg
        assert channel.visible() == ["new"]
        assert channel.send_calls == 1  # only the original send

    async def test_not_found_reposts_and_logs_warning(self, caplog):
        set_request_id("rid125")
        channel = FakeChannel()
        msg = await channel.send("old")
        msg.deleted = True

        with caplog.at_level(logging.WARNING, logger="utils.discord_edit"):
            result = await edit_or_repost(msg, channel=channel, content="new")

        assert result is not None and result is not msg
        assert channel.visible() == ["new"]
        assert any(
            "rid125" in r.getMessage()
            and str(msg.id) in r.getMessage()
            and str(result.id) in r.getMessage()
            and "re-posted" in r.getMessage()
            for r in caplog.records
        )

    @pytest.mark.parametrize(
        "error", [_forbidden(), _rate_limited(), _http_error(
            discord.errors.DiscordServerError, 503, 0, "Service Unavailable"
        )],
        ids=["403", "429", "503"],
    )
    async def test_other_errors_do_not_repost_and_warn(self, error, caplog):
        set_request_id("rid-other")
        channel = FakeChannel()
        msg = await channel.send("old")
        msg.edit_error = error

        with caplog.at_level(logging.WARNING, logger="utils.discord_edit"):
            result = await edit_or_repost(msg, channel=channel, content="new")

        assert result is None
        assert channel.send_calls == 1  # never re-sent
        assert any(
            r.levelno == logging.WARNING
            and "rid-other" in r.getMessage()
            and str(msg.id) in r.getMessage()
            for r in caplog.records
        )

    async def test_repost_failure_returns_none(self):
        channel = FakeChannel()
        msg = await channel.send("old")
        msg.deleted = True
        channel.send_error = _forbidden()

        assert await edit_or_repost(msg, channel=channel, content="new") is None

    async def test_budget_caps_reposts_per_logical_message(self, caplog):
        channel = FakeChannel()
        budget = RepostBudget(limit=2)
        msg = await channel.send("v0")
        for n in (1, 2):
            msg.deleted = True
            msg = await edit_or_repost(
                msg, channel=channel, budget=budget, content=f"v{n}"
            )
            assert msg is not None
        msg.deleted = True
        sends_before = channel.send_calls

        with caplog.at_level(logging.WARNING, logger="utils.discord_edit"):
            assert await edit_or_repost(
                msg, channel=channel, budget=budget, content="v3"
            ) is None
        assert "limit" in caplog.text
        assert budget.abandoned(msg)
        # Abandoned: later edits are skipped without touching Discord.
        edits_before = msg.edit_calls
        assert await edit_or_repost(
            msg, channel=channel, budget=budget, content="v4"
        ) is None
        assert msg.edit_calls == edits_before
        assert channel.send_calls == sends_before

    async def test_attachments_are_dropped_and_fallback_content_used(self):
        channel = FakeChannel()
        channel.send = AsyncMock(return_value=SimpleNamespace(id=5))
        msg = SimpleNamespace(id=4, edit=AsyncMock(side_effect=_not_found()))

        await edit_or_repost(
            msg,
            channel=channel,
            fallback_content="⏳",
            content="",
            attachments=[object()],
        )

        channel.send.assert_awaited_once_with(content="⏳")


# ── LiveRenderer drafts ─────────────────────────────────────────────────────
class TestDraftRepost:
    @pytest.fixture(autouse=True)
    def _inline_previews(self, monkeypatch):
        # Pins the inline preview path (STREAM_RENDER_DECOUPLED=0); the pump
        # is covered by tests/unit/test_live_renderer_pump.py (#151 B9).
        monkeypatch.setenv("STREAM_RENDER_DECOUPLED", "0")

    async def test_middle_chunk_deleted_keeps_order(self):
        channel = FakeChannel()
        delivered: list = []
        renderer, _status = _renderer(channel, delivered=delivered)

        assert await renderer._draft_live("A1\n\nB1\n\nC1")
        a, b, c = renderer._draft_msgs
        b.deleted = True

        assert await renderer._draft_live("A1\n\nB2\n\nC2")

        assert channel.visible() == ["A1", "B2", "C2"]
        new_b, new_c = renderer._draft_msgs[1:]
        assert renderer._draft_msgs[0] is a
        assert new_b is not b and new_c is not c
        assert c.deleted  # the old tail was removed, not left above
        assert renderer.delivery_message_ids == [a.id, new_b.id, new_c.id]
        assert new_b in delivered and new_c in delivered

    async def test_final_render_after_delete_lands_and_reports_delivered(self):
        channel = FakeChannel()
        renderer, _status = _renderer(channel)
        await renderer.incremental_send("最初の下書き")
        renderer._draft_msgs[0].deleted = True

        await renderer.render_incremental(
            "最初の下書き\n\n結果の報告です", final=True
        )

        assert channel.visible() == ["最初の下書き", "結果の報告です"]
        assert renderer.final_delivered is True

    async def test_unchanged_deleted_chunk_is_detected_at_freeze(self):
        channel = FakeChannel()
        renderer, _status = _renderer(channel)
        await renderer.incremental_send("A")
        renderer._draft_msgs[0].deleted = True

        # Chunk 0 is unchanged so it is never edited; the freeze-time check
        # must still notice the delete and re-post it above chunk 1.
        await renderer.render_incremental("A\n\nB", final=True)

        assert channel.visible() == ["A", "B"]
        assert renderer.final_delivered is True

    async def test_final_render_lost_when_repost_fails(self):
        channel = FakeChannel()
        renderer, _status = _renderer(channel)
        await renderer.incremental_send("下書き")
        renderer._draft_msgs[0].deleted = True
        channel.send_error = _forbidden()

        await renderer.render_incremental("下書き\n\n最終版", final=True)

        assert renderer.final_delivered is False

    async def test_preview_repost_uses_helper(self):
        channel = FakeChannel()
        renderer, _status = _renderer(channel)
        await renderer.plan_stream_preview("考え中", "計画")
        first = renderer._plan_state["msg"]
        first.deleted = True
        renderer._plan_state["last_edit"] = 0.0

        await renderer.plan_stream_preview("考え中→続き", "計画")

        assert renderer._plan_state["msg"] is not first
        assert "続き" in channel.visible()[-1]

    async def test_held_message_ids_cover_live_and_delivered(self):
        channel = FakeChannel()
        renderer, status = _renderer(channel)
        await status.initial_reply(was_queued=False)
        await renderer.incremental_send("本文")
        await renderer.plan_stream_preview("計画", "計画")

        held = renderer.held_message_ids()

        assert status.status_msg.id in held
        assert renderer._draft_msgs[0].id in held
        assert renderer._plan_state["msg"].id in held


# ── StatusController ────────────────────────────────────────────────────────
class TestStatusRepost:
    async def test_deleted_spinner_still_delivers_status_and_final(self):
        channel = FakeChannel()
        status = bot_ui.StatusController(_user_message(channel), track_task=_track_task)
        await status.initial_reply(was_queued=False)
        original = status.status_msg
        original.deleted = True

        assert await status._write_status(content="🔧 ツール実行中")
        assert status.status_msg is not original
        await status.edit_final("❌ エラーが発生しました")

        assert channel.visible() == ["❌ エラーが発生しました"]

    async def test_status_gives_up_quietly_after_limit(self):
        channel = FakeChannel()
        status = bot_ui.StatusController(_user_message(channel), track_task=_track_task)
        await status.initial_reply(was_queued=False)
        for _ in range(2):
            status.status_msg.deleted = True
            assert await status._write_status(content="frame")
        status.status_msg.deleted = True

        assert await status._write_status(content="frame") is False
        assert status.status_msg is None
        await status.edit_final("done")  # no-op, no crash


# ── publish fallback ────────────────────────────────────────────────────────
def _publish_deps(sender):
    return publish.PublishDeps(
        normalize_image_filenames=lambda text: text,
        extract_image_paths=Mock(return_value=[]),
        extract_file_paths=Mock(return_value=[]),
        is_attach_ignored=Mock(return_value=False),
        archive_images=Mock(return_value=[]),
        bind_response_message=Mock(),
        parse_segments=Mock(return_value=[]),
        mask_code_blocks=lambda text: text,
        has_tables=Mock(return_value=False),
        has_math=Mock(return_value=False),
        split_message=lambda text: [text],
        reply_chain_sender=Mock(return_value=sender),
        send_segmented=AsyncMock(),
        log_math_presentation=Mock(),
    )


def _lost_renderer():
    return SimpleNamespace(
        live_sent_any=True,
        committed="最終の本文",
        delivery_message_ids=[11],
        render_incremental=AsyncMock(),
        final_delivered=False,
        rendered_images=[],
        rendered_image_message_ids={},
    )


async def _publish(renderer, sender, delivery):
    return await publish.publish_response(
        message=SimpleNamespace(channel=SimpleNamespace(id=7), id=70),
        bot_user=SimpleNamespace(id=1),
        renderer=renderer,
        response_text="最終の本文",
        caller_is_admin=False,
        attachment_rejections=[],
        deps=_publish_deps(sender),
        delivery_state=delivery,
    )


class TestPublishFallback:
    async def test_body_not_delivered_when_final_and_fallback_fail(self):
        sender = SimpleNamespace(send=AsyncMock(side_effect=_forbidden()))
        delivery = publish.DeliveryState()

        with pytest.raises(discord.errors.Forbidden):
            await _publish(_lost_renderer(), sender, delivery)

        assert delivery.body_delivered is False

    async def test_incomplete_final_render_falls_back_to_fresh_send(self):
        sent = SimpleNamespace(id=99)
        sender = SimpleNamespace(send=AsyncMock(return_value=sent))
        delivery = publish.DeliveryState()

        result = await _publish(_lost_renderer(), sender, delivery)

        sender.send.assert_awaited_once_with("最終の本文")
        assert result.body_delivered is True
        assert 99 in result.message_ids

    async def test_complete_final_render_does_not_resend(self):
        sender = SimpleNamespace(send=AsyncMock())
        renderer = _lost_renderer()
        renderer.final_delivered = True
        delivery = publish.DeliveryState()

        result = await _publish(renderer, sender, delivery)

        sender.send.assert_not_awaited()
        assert result.body_delivered is True


# ── claude_tag anchor ───────────────────────────────────────────────────────
class TestClaudeTagAnchor:
    async def test_deleted_anchor_is_reposted_before_the_reply(self, monkeypatch):
        import config

        monkeypatch.setattr(config, "DEFAULT_LLM_PROVIDER", "claude")
        monkeypatch.setattr(
            ct,
            "call_with_tools",
            AsyncMock(return_value=("やっておきました", None, False)),
        )
        thread = FakeChannel(77777)
        anchor = await thread.send("タスクを整理しています…")
        anchor.deleted = True
        deps = ct.TagDeps(
            bot=SimpleNamespace(),
            sessions={},
            send_segmented=AsyncMock(),
            get_channel_sema=Mock(),
            get_http_session=AsyncMock(),
            track_task=_track_task,
        )

        ok = await ct._process(thread, anchor, "p", [], False, "p", 111, deps)

        assert ok is True
        replied_to = deps.send_segmented.await_args.args[0]
        assert replied_to is not anchor and not replied_to.deleted
        assert thread.visible() == ["-# ✅ タスク処理完了"]


# ── purge guard ─────────────────────────────────────────────────────────────
async def test_purge_skips_messages_held_by_running_turn(monkeypatch):
    bot_id = 100
    live = SimpleNamespace(id=1, author=SimpleNamespace(id=bot_id), delete=AsyncMock())
    old = SimpleNamespace(id=2, author=SimpleNamespace(id=bot_id), delete=AsyncMock())

    async def _history(**_kwargs):
        for m in (live, old):
            yield m

    notice = SimpleNamespace(delete=AsyncMock())
    channel = SimpleNamespace(
        history=lambda **kw: _history(**kw),
        send=AsyncMock(return_value=notice),
    )
    command = SimpleNamespace(
        id=999,
        author=SimpleNamespace(id=200),
        channel=channel,
        reference=None,
        reply=AsyncMock(),
        delete=AsyncMock(),
    )
    monkeypatch.setattr(prefix_commands.asyncio, "sleep", AsyncMock())
    runtime = RuntimeResources(
        background_tasks=set(), close_browser=AsyncMock()
    )
    runtime.register_renderer(SimpleNamespace(held_message_ids=lambda: {live.id}))

    handled = await prefix_commands.handle_prefix_commands(
        command,
        SimpleNamespace(user=SimpleNamespace(id=bot_id)),
        bare_text="!purge 2",
        is_dm=False,
        caller_is_admin=True,
        protected_message_ids=runtime.live_message_ids,
    )

    assert handled is True
    live.delete.assert_not_awaited()
    old.delete.assert_awaited_once()
    assert "生成中の応答 1件" in channel.send.await_args.args[0]
