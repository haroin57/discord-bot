"""Attachment kinds and groups downloaded concurrently, results in order (#151 C9).

Every wait here is on an event a fake downloader sets; the timeouts only turn
a hang into a failure.
"""

from __future__ import annotations

import asyncio
from io import BytesIO
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

from PIL import Image
import pytest

DIRECT = NS(id=11, filename="direct.png", content_type="image/png", size=1)
REPLY = NS(id=22, filename="reply.png", content_type="image/png", size=1)


@pytest.fixture(autouse=True)
def _flag_default(monkeypatch):
    # These tests exercise the default; flag-off tests set "0".
    monkeypatch.delenv("TURN_ATTACH_OVERLAP_ENABLED", raising=False)


def _group_of(attachments) -> str:
    return "direct" if attachments and attachments[0] is DIRECT else "reply"


class Downloads:
    """Fake downloaders; each kind of each group can be held on an event."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.gates: dict[str, asyncio.Event] = {}
        self.fail: dict[str, Exception] = {}
        self._started: dict[str, asyncio.Event] = {}
        self._finished: dict[str, asyncio.Event] = {}

    def gate(self, name: str) -> asyncio.Event:
        return self.gates.setdefault(name, asyncio.Event())

    async def started(self, name: str) -> None:
        await asyncio.wait_for(self._started.setdefault(name, asyncio.Event()).wait(), 10)

    async def finished(self, name: str) -> None:
        """Wait until ``name`` returned or raised."""
        await asyncio.wait_for(self._finished.setdefault(name, asyncio.Event()).wait(), 10)

    async def _step(self, name: str):
        self.events.append(f"{name} start")
        self._started.setdefault(name, asyncio.Event()).set()
        try:
            if name in self.gates:
                await self.gates[name].wait()
            if name in self.fail:
                raise self.fail[name]
            self.events.append(f"{name} end")
        finally:
            self._finished.setdefault(name, asyncio.Event()).set()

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


async def _prepare(
    downloads: Downloads | None, *, image_paths, binary_paths,
    direct=(DIRECT,), reply=(REPLY,), downloaders=None,
):
    from bot_pipeline import context
    from bot_pipeline.admission import AttachmentLimits

    def value(result):
        # A resolved future: never warns when a failing turn leaves it unread.
        future = asyncio.get_running_loop().create_future()
        future.set_result(result)
        return future

    if downloaders is None:
        assert downloads is not None
        downloaders = {
            "download_attachments": downloads.images,
            "download_text_attachments": downloads.texts,
            "download_arbitrary_attachments": downloads.binaries,
        }
    owner = NS(
        reply=value(("", list(reply), True)), links=value("question"), thread=value(""),
        cross_thread=value(""), mem0=None, invest_kb=None, history_search=None,
        history_embed=None, will_resume=False, close=AsyncMock(),
    )
    seams = dict(
        launch_context_tasks=lambda **kwargs: owner, sanitize=lambda x: x,
        cap_text=lambda x, n: x[:n], get_session=Mock(), is_session_fresh=Mock(),
        fetch_thread_context=AsyncMock(), fetch_channel_context=AsyncMock(),
        resolve_message_links=AsyncMock(), resolve_channel_mention_contexts=AsyncMock(),
        search_memories_smart=AsyncMock(), should_use_memory_llm_mode=Mock(),
        get_http_session=AsyncMock(return_value=object()),
        attachment_metadata_by_path=Mock(return_value={}),
        archive_images=Mock(return_value=[]),
    )
    seams.update(downloaders)
    deps = context.ContextDeps(**seams)
    config = context.ContextConfig(
        set(), 1000, 5, False, 3, 1, False, 1, False, 1,
        AttachmentLimits({"image/png"}, {"text/plain"}, 10, 10, 10),
    )
    return await context.prepare_context(
        bot=NS(), message=NS(attachments=list(direct), author=NS(id=111), channel=NS(id=222), id=333),
        status=NS(update=AsyncMock()), prompt="question", raw_user_text="question",
        caller_is_admin=True, mem0_user_id="111", will_resume_override=False,
        image_paths=image_paths, binary_paths=binary_paths, config=config, deps=deps,
    )


@pytest.mark.asyncio
async def test_texts_and_the_other_group_start_while_images_are_in_flight():
    downloads = Downloads()
    held = downloads.gate("direct images")
    task = asyncio.create_task(_prepare(downloads, image_paths=[], binary_paths=[]))
    await downloads.started("direct texts")
    await downloads.started("reply images")
    await downloads.finished("direct texts")
    # Arbitraries consult this group's image/text receipts: they wait.
    assert "direct binaries start" not in downloads.events
    held.set()
    result = await asyncio.wait_for(task, 10)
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
    await downloads.finished("reply binaries")  # reply group finishes first
    assert "direct texts end" not in downloads.events
    held.set()
    result = await asyncio.wait_for(task, 10)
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
    await downloads.finished("direct binaries")
    await downloads.finished("reply images")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
    assert image_paths == ["/fake/direct.png", "/fake/reply.png"]
    assert binary_paths == ["/fake/direct.bin"]
    assert "reply binaries start" not in downloads.events


@pytest.mark.asyncio
async def test_text_failure_while_images_are_in_flight_waits_for_them():
    downloads = Downloads()
    held = downloads.gate("direct images")
    downloads.fail["direct texts"] = RuntimeError("direct texts failed")
    image_paths: list[str] = []
    binary_paths: list[str] = []
    task = asyncio.create_task(
        _prepare(downloads, image_paths=image_paths, binary_paths=binary_paths)
    )
    await downloads.finished("direct texts")
    await downloads.finished("reply binaries")
    # The sibling image download is not abandoned mid-write: the turn waits
    # for it so its file reaches cleanup, and arbitraries never start.
    assert not task.done()
    assert "direct binaries start" not in downloads.events
    held.set()
    with pytest.raises(RuntimeError, match="direct texts failed"):
        await asyncio.wait_for(task, 10)
    assert image_paths == ["/fake/direct.png", "/fake/reply.png"]
    assert binary_paths == ["/fake/reply.bin"]
    assert "direct binaries start" not in downloads.events


@pytest.mark.asyncio
async def test_flag_off_restores_the_sequential_order(monkeypatch):
    monkeypatch.setenv("TURN_ATTACH_OVERLAP_ENABLED", "0")
    downloads = Downloads()
    result = await _prepare(downloads, image_paths=[], binary_paths=[])
    assert downloads.events == [
        f"{group} {kind} {edge}"
        for group in ("direct", "reply")
        for kind in ("images", "texts", "binaries")
        for edge in ("start", "end")
    ]
    await result.close()


@pytest.mark.asyncio
async def test_flag_off_failure_stops_before_the_next_kind_and_group(monkeypatch):
    monkeypatch.setenv("TURN_ATTACH_OVERLAP_ENABLED", "0")
    downloads = Downloads()
    downloads.fail["direct texts"] = RuntimeError("direct texts failed")
    image_paths: list[str] = []
    with pytest.raises(RuntimeError, match="direct texts failed"):
        await _prepare(downloads, image_paths=image_paths, binary_paths=[])
    assert downloads.events == [
        "direct images start", "direct images end", "direct texts start",
    ]
    assert image_paths == ["/fake/direct.png"]


# ---------------------------------------------------------------------------
# The real downloaders share one semaphore across kinds and groups
# ---------------------------------------------------------------------------


def _png() -> bytes:
    stream = BytesIO()
    Image.new("RGB", (2, 2), "blue").save(stream, format="PNG")
    return stream.getvalue()


class GatedSession:
    """Counts GETs in flight; each one holds until ``release`` is set."""

    def __init__(self, bodies: dict[str, bytes], limit: int) -> None:
        self.bodies = bodies
        self.limit = limit
        self.active = 0
        self.max_active = 0
        self.gets: list[str] = []
        self.full = asyncio.Event()
        self.release = asyncio.Event()

    def get(self, url, *, allow_redirects):
        assert allow_redirects is False
        return GatedResponse(self, url)


class GatedResponse:
    status = 200

    def __init__(self, session: GatedSession, url: str) -> None:
        self.session = session
        self.url = url
        self.content = self

    async def __aenter__(self):
        session = self.session
        session.gets.append(self.url)
        session.active += 1
        session.max_active = max(session.max_active, session.active)
        if session.active >= session.limit:
            session.full.set()
        await session.release.wait()
        return self

    async def __aexit__(self, *_args):
        self.session.active -= 1
        return False

    async def iter_chunked(self, _size):
        yield self.session.bodies[self.url]


@pytest.mark.asyncio
async def test_downloads_never_exceed_the_shared_semaphore(tmp_path, monkeypatch):
    from utils import attachments

    # Above one kind's two parallel images, so reaching it needs the kinds
    # and groups to overlap; the assertion is that they never go past it.
    limit = 3
    monkeypatch.setattr(attachments, "_download_semaphore", asyncio.Semaphore(limit))
    monkeypatch.setattr(attachments, "ATTACHMENT_DIR", str(tmp_path))
    monkeypatch.setattr(attachments, "_host_is_allowed", lambda _url: True)

    def item(n: int, mime: str, filename: str):
        return NS(id=n, url=f"https://cdn.example.invalid/{n}", content_type=mime,
                  filename=filename, size=0)

    # The arbitrary pass caps its candidates before skipping validated ones,
    # so the PDF goes first.
    direct = [
        item(5, "application/pdf", "c.pdf"),
        item(1, "image/png", "a.png"), item(2, "image/png", "b.png"),
        item(3, "text/plain", "a.txt"), item(4, "text/plain", "b.txt"),
    ]
    reply = [item(6, "image/png", "d.png"), item(7, "text/plain", "d.txt")]
    bodies = {
        a.url: _png() if a.content_type == "image/png" else b"fixture text"
        for a in direct + reply
    }
    session = GatedSession(bodies, limit)
    task = asyncio.create_task(
        _prepare(
            None, image_paths=[], binary_paths=[], direct=direct, reply=reply,
            downloaders={
                "get_http_session": AsyncMock(return_value=session),
                "download_attachments": attachments.download_attachments,
                "download_text_attachments": attachments.download_text_attachments,
                "download_arbitrary_attachments": attachments.download_arbitrary_attachments,
            },
        )
    )
    await asyncio.wait_for(session.full.wait(), 10)
    for _ in range(50):  # room for one more download to start if it could
        await asyncio.sleep(0)
    assert session.active == limit
    session.release.set()
    result = await asyncio.wait_for(task, 10)
    assert session.max_active == limit
    assert sorted(session.gets) == sorted(bodies)
    assert len(result.attachment_artifacts.images) == 3
    assert len(result.text_attachments) == 3
    assert [m["filename"] for m in result.arbitrary_attachments] == ["c.pdf"]
    await result.close()
