"""Stream previews rendered by one pump task per renderer (#151 B9)."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

import bot_ui


class FakeMessage:
    def __init__(self, api: "FakeDiscord", message_id: int, content: str) -> None:
        self._api = api
        self.id = message_id
        self.content = content
        self.deleted = False

    async def edit(self, *, content=None, **_kwargs):
        await self._api.call("edit", content)
        self.content = content
        return self

    async def delete(self):
        self.deleted = True


class FakeDiscord:
    """Every REST call waits on ``gate`` (open by default) and is logged."""

    def __init__(self) -> None:
        self.gate = asyncio.Event()
        self.gate.set()
        self.log: list[tuple[str, str]] = []
        self.started: list[tuple[str, str]] = []
        self.next_id = 500

    async def call(self, verb: str, content):
        self.started.append((verb, content))
        await self.gate.wait()
        self.log.append((verb, content))

    async def post(self, verb: str, content):
        await self.call(verb, content)
        self.next_id += 1
        return FakeMessage(self, self.next_id, content)


def _renderer(api: FakeDiscord, *, delivered=None):
    tasks: set[asyncio.Task] = set()

    def track(coro, *, name=None):
        task = asyncio.create_task(coro, name=name)
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return task

    async def reply(content=None, **_kwargs):
        return await api.post("reply", content)

    async def send(content=None, **_kwargs):
        return await api.post("send", content)

    async def fetch_message(_message_id):
        return None

    channel = NS(id=222, send=send, fetch_message=fetch_message)
    message = NS(id=333, channel=channel, reply=reply)
    status = NS(reposition=AsyncMock())
    renderer = bot_ui.LiveRenderer(
        message,
        status,
        track_task=track,
        job=NS(phase=None),
        split_message=lambda text, limit, numbered=False: [text],
        delivery_callback=(delivered.append if delivered is not None else None),
    )
    return renderer, tasks


@pytest.fixture(autouse=True)
def _fast_cadence(monkeypatch):
    monkeypatch.delenv("STREAM_RENDER_DECOUPLED", raising=False)
    monkeypatch.setattr(bot_ui.LiveRenderer, "STREAM_FIRST_FOLLOWUP_S", 0.02)
    monkeypatch.setattr(bot_ui.LiveRenderer, "STREAM_EDIT_INTERVAL_S", 0.05)


async def _settle(loops: int = 30) -> None:
    for _ in range(loops):
        await asyncio.sleep(0)


async def _until(predicate, *, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.005)


@pytest.mark.asyncio
async def test_callbacks_return_without_waiting_for_discord():
    api = FakeDiscord()
    api.gate.clear()
    renderer, _tasks = _renderer(api)
    for call in (
        renderer.stream_preview("hello"),
        renderer.plan_stream_preview("thinking", "計画"),
        renderer.plan_finalize(),
        renderer.scratch_stream_preview("notes", "draft", "write"),
        renderer.scratch_finalize(),
    ):
        await asyncio.wait_for(call, timeout=0.5)
    await _settle()
    assert api.started and api.log == []  # a REST call is in flight, not awaited
    api.gate.set()
    await renderer.aclose()


@pytest.mark.asyncio
async def test_first_non_whitespace_delta_posts_immediately(monkeypatch):
    monkeypatch.setattr(bot_ui.LiveRenderer, "STREAM_EDIT_INTERVAL_S", 30.0)
    monkeypatch.setattr(bot_ui.LiveRenderer, "STREAM_FIRST_FOLLOWUP_S", 30.0)
    api = FakeDiscord()
    renderer, _tasks = _renderer(api)
    await renderer.stream_preview("\n")  # nothing to show yet: no render
    await _settle()
    assert api.log == []
    await renderer.stream_preview("\nHi")
    await _until(lambda: api.log == [("reply", "Hi")])
    assert renderer.live_sent_any
    await renderer.aclose()


@pytest.mark.asyncio
async def test_latest_preview_wins_while_a_render_is_in_flight():
    api = FakeDiscord()
    renderer, _tasks = _renderer(api)
    api.gate.clear()
    await renderer.stream_preview("A")
    await _until(lambda: api.started == [("reply", "A")])
    for text in ("AB", "ABC", "ABCD"):
        await renderer.stream_preview(text)
    api.gate.set()
    await _until(lambda: ("edit", "ABCD") in api.log)
    assert api.log == [("reply", "A"), ("edit", "ABCD")]
    await renderer.aclose()


@pytest.mark.asyncio
async def test_trailing_preview_is_flushed_without_another_delta():
    api = FakeDiscord()
    renderer, _tasks = _renderer(api)
    await renderer.stream_preview("A")
    await _until(lambda: api.log == [("reply", "A")])
    await renderer.stream_preview("A and the rest")  # inside the cadence window
    await _until(lambda: ("edit", "A and the rest") in api.log)
    await renderer.aclose()


@pytest.mark.asyncio
async def test_cadence_is_measured_from_the_actual_render(monkeypatch):
    monkeypatch.setattr(bot_ui.LiveRenderer, "STREAM_FIRST_FOLLOWUP_S", 0.2)
    api = FakeDiscord()
    renderer, _tasks = _renderer(api)
    api.gate.clear()
    await renderer.stream_preview("A")
    await asyncio.sleep(0.3)  # the first render is stuck in REST meanwhile
    await renderer.stream_preview("AB")
    api.gate.set()
    await _until(lambda: api.log == [("reply", "A")])
    landed = time.monotonic()
    await _until(lambda: ("edit", "AB") in api.log)
    assert time.monotonic() - landed >= 0.15
    await renderer.aclose()


@pytest.mark.asyncio
async def test_no_stale_preview_renders_after_incremental_send():
    api = FakeDiscord()
    renderer, _tasks = _renderer(api)
    api.gate.clear()
    await renderer.stream_preview("partial")
    await _until(lambda: api.started == [("reply", "partial")])
    await renderer.stream_preview("partial plus stale tail")  # queued
    commit = asyncio.create_task(renderer.incremental_send("final turn text"))
    await _settle()
    assert not commit.done()  # waits for the in-flight render, then renders
    api.gate.set()
    await commit
    await renderer.aclose()
    assert api.log == [("reply", "partial"), ("edit", "final turn text")]
    assert renderer.committed == "final turn text"


@pytest.mark.asyncio
async def test_final_render_preempts_a_queued_preview():
    api = FakeDiscord()
    renderer, _tasks = _renderer(api)
    await renderer.stream_preview("draft")
    await _until(lambda: api.log == [("reply", "draft")])
    await renderer.stream_preview("draft that never shows")
    await renderer.render_incremental("the answer", final=True)
    await asyncio.sleep(0.1)
    await renderer.aclose()
    assert api.log == [("reply", "draft"), ("edit", "the answer")]


@pytest.mark.asyncio
async def test_settle_stream_drops_a_queued_preview_before_publish(monkeypatch):
    monkeypatch.setattr(bot_ui.LiveRenderer, "STREAM_FIRST_FOLLOWUP_S", 30.0)
    api = FakeDiscord()
    renderer, _tasks = _renderer(api)
    await renderer.stream_preview("draft")
    await _until(lambda: api.log == [("reply", "draft")])
    await renderer.stream_preview("draft and a stripped token")
    await renderer.settle_stream()
    await asyncio.sleep(0.05)
    assert api.log == [("reply", "draft")]
    await renderer.aclose()


@pytest.mark.asyncio
async def test_prepare_response_settles_the_stream_first():
    from bot_pipeline import publish

    order: list[str] = []

    class Renderer:
        tool_notice_task = None
        tool_notice_msg = None
        live_sent_any = True

        async def settle_stream(self):
            order.append("settle")

        def clear_tool_notice_msg(self):
            pass

    class Status:
        def cancel_pending(self):
            order.append("cancel_pending")

    await publish.prepare_response(
        message=NS(channel=NS(id=222), author=NS(id=111), reply=AsyncMock()),
        status=Status(),
        renderer=Renderer(),
        response_text="answer",
        raw_user_text="question",
        strip_numeric_inline_code=lambda text: text,
    )
    assert order[0] == "settle"


@pytest.mark.asyncio
async def test_plan_finalize_is_an_ordered_barrier():
    api = FakeDiscord()
    renderer, _tasks = _renderer(api)
    api.gate.clear()
    await renderer.plan_stream_preview("step one", "計画")
    await renderer.plan_finalize()
    await renderer.plan_stream_preview("second block", "計画")
    api.gate.set()
    await _until(lambda: len(api.log) == 3)
    await renderer.aclose()
    verbs = [verb for verb, _content in api.log]
    assert verbs == ["send", "edit", "edit"]
    assert "step one" in api.log[0][1]
    assert api.log[1][1] == "-# 🧠 計画"  # the collapse lands between the two
    assert "second block" in api.log[2][1]


@pytest.mark.asyncio
async def test_finalize_after_a_queued_preview_renders_it_then_collapses():
    api = FakeDiscord()
    renderer, _tasks = _renderer(api)
    api.gate.clear()
    await renderer.scratch_stream_preview("notes", "a", "write")
    await renderer.scratch_finalize()
    api.gate.set()
    await _until(lambda: len(api.log) == 2)
    await renderer.aclose()
    assert api.log[0][0] == "send" and "notes" in api.log[0][1]
    assert api.log[1] == ("edit", "-# 💭 メモ「notes」")


@pytest.mark.asyncio
async def test_render_errors_do_not_stop_the_pump():
    api = FakeDiscord()
    renderer, _tasks = _renderer(api)

    async def broken(*_args, **_kwargs):
        raise RuntimeError("render bug")

    renderer.render_incremental = broken
    await renderer.stream_preview("A")
    await _settle()
    del renderer.render_incremental  # back to the class method
    await renderer.plan_stream_preview("still alive", "計画")
    await _until(lambda: any("still alive" in content for _verb, content in api.log))
    await renderer.aclose()


@pytest.mark.asyncio
async def test_aclose_is_idempotent_and_leaves_no_task():
    api = FakeDiscord()
    renderer, tasks = _renderer(api)
    await renderer.stream_preview("A")
    await _until(lambda: api.log == [("reply", "A")])
    await renderer.aclose()
    await renderer.aclose()
    await _settle()
    assert not tasks
    await renderer.stream_preview("after close")
    await _settle()
    assert not tasks and api.log == [("reply", "A")]
    pending = [
        task for task in asyncio.all_tasks()
        if task is not asyncio.current_task() and not task.done()
    ]
    assert pending == []


@pytest.mark.asyncio
async def test_aclose_waits_for_an_in_flight_send_and_registers_it():
    api = FakeDiscord()
    delivered: list = []
    renderer, tasks = _renderer(api, delivered=delivered)
    api.gate.clear()
    await renderer.stream_preview("draft")
    await _until(lambda: api.started == [("reply", "draft")])
    closing = asyncio.create_task(renderer.aclose())
    await _settle()
    assert not closing.done()
    api.gate.set()
    await closing
    assert renderer.live_sent_any
    assert renderer.delivery_message_ids == [delivered[0].id]
    await _settle()
    assert not tasks


@pytest.mark.asyncio
async def test_aclose_bound_cancels_a_stuck_pump(monkeypatch):
    monkeypatch.setattr(bot_ui.LiveRenderer, "PUMP_CLOSE_WAIT_S", 0.05)
    api = FakeDiscord()
    renderer, tasks = _renderer(api)
    api.gate.clear()
    await renderer.stream_preview("draft")
    await _until(lambda: api.started == [("reply", "draft")])
    await renderer.aclose()
    await _settle()
    assert not tasks
    assert api.log == []


@pytest.mark.asyncio
async def test_cancelled_aclose_still_stops_the_pump():
    api = FakeDiscord()
    renderer, tasks = _renderer(api)
    api.gate.clear()
    await renderer.stream_preview("draft")
    await _until(lambda: api.started == [("reply", "draft")])
    closing = asyncio.create_task(renderer.aclose())
    await _settle()
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing
    await _settle()
    assert not tasks


@pytest.mark.asyncio
async def test_release_renderer_closes_the_pump():
    from bot_pipeline.runtime import RuntimeResources

    api = FakeDiscord()
    renderer, tasks = _renderer(api)
    resources = RuntimeResources(background_tasks=set(), close_browser=AsyncMock())
    resources.register_renderer(renderer)
    await renderer.stream_preview("A")
    await _until(lambda: api.log == [("reply", "A")])
    await renderer.stream_preview("AB")  # queued, dropped by the release
    await resources.release_renderer(renderer)
    await _settle()
    assert not tasks
    assert api.log == [("reply", "A")]


@pytest.mark.asyncio
async def test_flag_off_keeps_the_inline_throttled_render(monkeypatch):
    monkeypatch.setenv("STREAM_RENDER_DECOUPLED", "0")
    monkeypatch.setattr(bot_ui.LiveRenderer, "STREAM_EDIT_INTERVAL_S", 30.0)
    api = FakeDiscord()
    renderer, tasks = _renderer(api)
    api.gate.clear()
    preview = asyncio.create_task(renderer.stream_preview("A"))
    await _settle()
    assert not preview.done()  # the stream waits for Discord, as before
    api.gate.set()
    await preview
    assert api.log == [("reply", "A")]
    await renderer.stream_preview("AB")  # throttled and dropped, as before
    await renderer.aclose()
    assert api.log == [("reply", "A")] and not tasks


@pytest.mark.asyncio
async def test_flag_off_keeps_the_whitespace_first_delta_throttle(monkeypatch):
    monkeypatch.setenv("STREAM_RENDER_DECOUPLED", "0")
    monkeypatch.setattr(bot_ui.LiveRenderer, "STREAM_EDIT_INTERVAL_S", 30.0)
    api = FakeDiscord()
    renderer, _tasks = _renderer(api)
    await renderer.stream_preview("\n")
    await renderer.stream_preview("\nHi")
    assert api.log == []  # last_edit was set by the empty render (old behaviour)


async def _preview_sequence(renderer) -> None:
    await renderer.plan_stream_preview("first plan", "計画")
    await renderer.plan_finalize()
    await renderer.plan_stream_preview("checking the draft", "検証")
    await renderer.plan_finalize()
    await renderer.plan_stream_preview("second plan", "計画")
    await renderer.plan_finalize()
    await renderer.scratch_stream_preview("notes", "line one\nline two", "write")
    await renderer.scratch_finalize()
    await renderer.scratch_stream_preview("todo", "item", "append")
    await renderer.scratch_finalize()


@pytest.mark.asyncio
@pytest.mark.parametrize("decoupled", ["0", "1"])
async def test_pump_posts_what_the_inline_path_posts(monkeypatch, decoupled):
    """Same previews and finalizes, one per block: the same Discord calls."""
    monkeypatch.setattr(bot_ui.LiveRenderer, "STREAM_EDIT_INTERVAL_S", 0.0)
    monkeypatch.setattr(bot_ui.LiveRenderer, "STREAM_FIRST_FOLLOWUP_S", 0.0)
    expected_api = FakeDiscord()
    monkeypatch.setenv("STREAM_RENDER_DECOUPLED", "0")
    inline, _ = _renderer(expected_api)
    await _preview_sequence(inline)

    monkeypatch.setenv("STREAM_RENDER_DECOUPLED", decoupled)
    api = FakeDiscord()
    renderer, tasks = _renderer(api)
    await _preview_sequence(renderer)
    await renderer.aclose()
    await _settle()
    assert api.log == expected_api.log
    assert api.log[-1] == ("edit", "-# 💭 メモ「notes」\n-# 💭 メモ「todo」")
    assert ("edit", "-# 🧠 計画 ×2\n-# 🔎 検証") in api.log
    assert not tasks
