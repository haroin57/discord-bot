"""Attachment kinds and groups downloaded concurrently, results in order (#151 C9)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

DIRECT = NS(id=11, filename="direct.png", content_type="image/png", size=1)
REPLY = NS(id=22, filename="reply.png", content_type="image/png", size=1)


def _group_of(attachments) -> str:
    return "direct" if attachments and attachments[0] is DIRECT else "reply"


class Downloads:
    """Fake downloaders; each kind of each group can be held on an event."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.gates: dict[str, asyncio.Event] = {}
        self.fail: dict[str, Exception] = {}

    def gate(self, name: str) -> asyncio.Event:
        return self.gates.setdefault(name, asyncio.Event())

    async def _step(self, name: str):
        self.events.append(f"{name} start")
        if name in self.gates:
            await self.gates[name].wait()
        if name in self.fail:
            raise self.fail[name]
        self.events.append(f"{name} end")

    async def images(self, _http, attachments):
        group = _group_of(attachments)
        await self._step(f"{group} images")
        return [f"/fake/{group}.png"]

    async def texts(self, _http, attachments):
        group = _group_of(attachments)
        await self._step(f"{group} texts")
        return [(f"{group}.txt", f"{group} text")]

    async def binaries(self, _http, attachments, *, caller_is_admin):
        group = _group_of(attachments)
        await self._step(f"{group} binaries")
        return [{"path": f"/fake/{group}.bin", "filename": f"{group}.bin"}]


async def _prepare(downloads: Downloads, *, image_paths, binary_paths):
    from bot_pipeline import context
    from bot_pipeline.admission import AttachmentLimits

    def value(result):
        # A resolved future: never warns when a failing turn leaves it unread.
        future = asyncio.get_running_loop().create_future()
        future.set_result(result)
        return future

    owner = NS(
        reply=value(("", [REPLY], True)), links=value("question"), thread=value(""),
        cross_thread=value(""), mem0=None, invest_kb=None, history_search=None,
        history_embed=None, will_resume=False, close=AsyncMock(),
    )
    deps = context.ContextDeps(
        launch_context_tasks=lambda **kwargs: owner, sanitize=lambda x: x,
        cap_text=lambda x, n: x[:n], get_session=Mock(), is_session_fresh=Mock(),
        fetch_thread_context=AsyncMock(), fetch_channel_context=AsyncMock(),
        resolve_message_links=AsyncMock(), resolve_channel_mention_contexts=AsyncMock(),
        search_memories_smart=AsyncMock(), should_use_memory_llm_mode=Mock(),
        get_http_session=AsyncMock(return_value=object()),
        download_attachments=downloads.images,
        attachment_metadata_by_path=Mock(return_value={}),
        archive_images=Mock(return_value=[]),
        download_text_attachments=downloads.texts,
        download_arbitrary_attachments=downloads.binaries,
    )
    config = context.ContextConfig(
        set(), 1000, 5, False, 3, 1, False, 1, False, 1,
        AttachmentLimits({"image/png"}, {"text/plain"}, 10, 10, 10),
    )
    return await context.prepare_context(
        bot=NS(), message=NS(attachments=[DIRECT], author=NS(id=111), channel=NS(id=222), id=333),
        status=NS(update=AsyncMock()), prompt="question", raw_user_text="question",
        caller_is_admin=True, mem0_user_id="111", will_resume_override=False,
        image_paths=image_paths, binary_paths=binary_paths, config=config, deps=deps,
    )


async def _settle(loops: int = 20) -> None:
    for _ in range(loops):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_texts_and_the_other_group_start_while_images_are_in_flight():
    downloads = Downloads()
    held = downloads.gate("direct images")
    task = asyncio.create_task(_prepare(downloads, image_paths=[], binary_paths=[]))
    await _settle()
    assert "direct texts start" in downloads.events
    assert "reply images start" in downloads.events
    # Arbitraries consult this group's image/text receipts: they wait.
    assert "direct binaries start" not in downloads.events
    held.set()
    result = await task
    events = downloads.events
    assert events.index("direct binaries start") > events.index("direct images end")
    assert events.index("direct binaries start") > events.index("direct texts end")
    await result.close()


@pytest.mark.asyncio
async def test_results_keep_group_and_kind_order_when_completion_order_differs():
    downloads = Downloads()
    held = downloads.gate("direct texts")
    image_paths: list[str] = []
    binary_paths: list[str] = []
    task = asyncio.create_task(
        _prepare(downloads, image_paths=image_paths, binary_paths=binary_paths)
    )
    await _settle()
    assert "reply binaries end" in downloads.events  # reply group finished first
    held.set()
    result = await task
    artifacts = result.attachment_artifacts
    assert [a.path for a in artifacts.images] == ["/fake/direct.png", "/fake/reply.png"]
    assert [a.provenance.origin for a in artifacts.images] == [
        "discord-message", "discord-reply",
    ]
    assert result.text_attachments == [
        ("direct.txt", "direct text"), ("reply.txt", "reply text"),
    ]
    assert [t.filename for t in artifacts.texts] == ["direct.txt", "reply.txt"]
    assert [m["filename"] for m in result.arbitrary_attachments] == [
        "direct.bin", "reply.bin",
    ]
    assert image_paths == ["/fake/direct.png", "/fake/reply.png"]
    assert binary_paths == ["/fake/direct.bin", "/fake/reply.bin"]
    await result.close()


@pytest.mark.asyncio
async def test_a_failure_still_hands_every_landed_path_to_cleanup():
    downloads = Downloads()
    downloads.fail["reply texts"] = RuntimeError("reply texts failed")
    downloads.fail["direct binaries"] = ValueError("direct binaries failed")
    image_paths: list[str] = []
    binary_paths: list[str] = []
    with pytest.raises(ValueError, match="direct binaries failed"):
        # The first failure in group order propagates, as with serial groups.
        await _prepare(downloads, image_paths=image_paths, binary_paths=binary_paths)
    assert image_paths == ["/fake/direct.png", "/fake/reply.png"]
    assert binary_paths == []


@pytest.mark.asyncio
async def test_cancellation_hands_landed_paths_to_cleanup():
    downloads = Downloads()
    downloads.gate("reply texts")
    image_paths: list[str] = []
    binary_paths: list[str] = []
    task = asyncio.create_task(
        _prepare(downloads, image_paths=image_paths, binary_paths=binary_paths)
    )
    await _settle()
    assert "direct binaries end" in downloads.events
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert image_paths == ["/fake/direct.png", "/fake/reply.png"]
    assert binary_paths == ["/fake/direct.bin"]
    assert "reply binaries start" not in downloads.events
