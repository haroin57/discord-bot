"""Stream previews rendered by one pump task per renderer (#151 B9).

Cadence decisions are tested on a fake clock (``clock``); real time only
bounds waits for a positive outcome, so a slow runner cannot flip a result.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import discord
import pytest

import bot_ui


def _not_found():
    response = NS(status=404, reason="Unknown Message")
    return discord.errors.NotFound(response, {"code": 10008, "message": "Unknown Message"})


class FakeMessage:
    def __init__(self, api: "FakeDiscord", message_id: int, content: str) -> None:
        self._api = api
        self.id = message_id
        self.content = content
        self.deleted = False
        self.gone = False  # deleted by someone else: edits raise NotFound

    async def edit(self, *, content=None, **_kwargs):
        if self.gone:
            self._api.started.append(("edit-404", content))
            raise _not_found()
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


def _tracker():
    tasks: set[asyncio.Task] = set()

    def track(coro, *, name=None):
        task = asyncio.create_task(coro, name=name)
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return task

    return track, tasks


def _renderer(api: FakeDiscord, *, delivered=None, status=None, reply=None,
              split_message=None, track=None):
    tasks: set[asyncio.Task] = set()
    if track is None:
        track, tasks = _tracker()

    async def api_reply(content=None, **_kwargs):
        return await api.post("reply", content)

    async def send(content=None, **_kwargs):
        return await api.post("send", content)

    async def fetch_message(_message_id):
        return None

    channel = NS(id=222, send=send, fetch_message=fetch_message)
    message = NS(id=333, channel=channel, reply=reply or api_reply)
    renderer = bot_ui.LiveRenderer(
        message,
        status if status is not None else NS(reposition=AsyncMock()),
        track_task=track,
        job=NS(phase=None),
        split_message=split_message or (lambda text, limit, numbered=False: [text]),
        delivery_callback=(delivered.append if delivered is not None else None),
    )
    return renderer, tasks


@pytest.fixture(autouse=True)
def _fast_cadence(monkeypatch):
    monkeypatch.delenv("STREAM_RENDER_DECOUPLED", raising=False)
    monkeypatch.setattr(bot_ui.LiveRenderer, "STREAM_FIRST_FOLLOWUP_S", 0.02)
    monkeypatch.setattr(bot_ui.LiveRenderer, "STREAM_EDIT_INTERVAL_S", 0.05)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch):
    """``bot_ui``'s monotonic clock, advanced only by the test."""
    fake = FakeClock()
    proxy = NS(**{name: getattr(time, name) for name in dir(time) if not name.startswith("__")})
    proxy.monotonic = fake
    monkeypatch.setattr(bot_ui, "time", proxy)
    return fake


async def _settle(loops: int = 30) -> None:
    """Yield a while; only used before asserting that something did NOT happen."""
    for _ in range(loops):
        await asyncio.sleep(0)


async def _until(predicate, *, timeout: float = 10.0) -> None:
    """Poll ``predicate`` until it holds; the bound only catches a hang."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.002)


async def _parked(renderer) -> None:
    """Wait until the pump has run everything that is due and sleeps.

    Only meaningful right after an offer or an explicit wake: the flag is
    also clear while a render woken by a timeout runs.
    """
    await _until(lambda: not renderer._pump_wake.is_set())


async def _rendered(renderer, kind: str, count: int) -> None:
    """Wait until the pump finished ``count`` renders of ``kind``.

    The fake Discord logs a call before the render returns, and the cadence
    window is stamped after it (in the render's ``finally``). Advancing the
    fake clock in between would move the window: wait for this first.
    """
    await _until(lambda: renderer._cadence[kind]["renders"] >= count)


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
        await asyncio.wait_for(call, timeout=5)
    await _until(lambda: api.started)
    assert api.log == []  # a REST call is in flight, not awaited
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
async def test_cadence_is_measured_from_the_actual_render(monkeypatch, clock):
    monkeypatch.setattr(bot_ui.LiveRenderer, "STREAM_FIRST_FOLLOWUP_S", 0.5)
    api = FakeDiscord()
    renderer, _tasks = _renderer(api)
    api.gate.clear()
    await renderer.stream_preview("A")
    await _until(lambda: api.started == [("reply", "A")])
    clock.now += 10  # the first render is stuck in REST meanwhile
    await renderer.stream_preview("AB")
    api.gate.set()
    await _until(lambda: api.log == [("reply", "A")])
    await _rendered(renderer, "text", 1)
    await _parked(renderer)
    clock.now += 0.4  # inside the window that started when "A" landed
    await renderer.stream_preview("AB")
    await _parked(renderer)
    await _settle()
    assert api.log == [("reply", "A")]
    clock.now += 0.1
    await renderer.stream_preview("AB")
    await _until(lambda: api.log == [("reply", "A"), ("edit", "AB")])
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
@pytest.mark.parametrize("supersede", ["final", "commit"])
async def test_final_or_commit_while_the_pump_sleeps_on_a_not_due_slot(clock, supersede):
    api = FakeDiscord()
    renderer, _tasks = _renderer(api)
    await renderer.stream_preview("draft")
    await _until(lambda: api.log == [("reply", "draft")])
    await _rendered(renderer, "text", 1)
    clock.now += 0.01
    await renderer.stream_preview("draft that never shows")
    await _parked(renderer)  # sleeping until the slot is due
    if supersede == "final":
        await renderer.render_incremental("the answer", final=True)
    else:
        await renderer.incremental_send("the answer")
    clock.now += 100  # long past due: the dropped slot still never renders
    renderer._pump_wake.set()
    await _parked(renderer)
    await _settle()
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

    attempted = asyncio.Event()

    async def broken(*_args, **_kwargs):
        attempted.set()
        raise RuntimeError("render bug")

    renderer.render_incremental = broken
    await renderer.stream_preview("A")
    await asyncio.wait_for(attempted.wait(), 10)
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
    await _until(lambda: not tasks)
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
    await _until(lambda: not tasks)


@pytest.mark.asyncio
async def test_aclose_while_a_first_post_is_in_flight_records_it_when_it_lands(monkeypatch):
    monkeypatch.setattr(bot_ui.LiveRenderer, "PUMP_CLOSE_WAIT_S", 0.05)
    api = FakeDiscord()
    delivered: list = []
    renderer, tasks = _renderer(api, delivered=delivered)
    api.gate.clear()
    await renderer.stream_preview("draft")
    await _until(lambda: api.started == [("reply", "draft")])
    pump = renderer._pump_task
    await asyncio.wait_for(renderer.aclose(), 5)  # bounded: does not hang
    assert pump.done()
    assert api.log == []
    api.gate.set()  # Discord answers after the pump was cancelled
    await _until(lambda: not tasks)
    posted = delivered[0]
    assert api.log == [("reply", "draft")]
    assert renderer._draft_msgs == [posted]  # no orphan draft
    assert renderer.delivery_message_ids == [posted.id]
    assert posted.id in renderer.held_message_ids()
    assert renderer.live_sent_any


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
    await _until(lambda: renderer._pump_task.done())
    api.gate.set()  # the post already sent still lands and is recorded
    await _until(lambda: not tasks)
    assert [m.content for m in renderer._draft_msgs] == ["draft"]


@pytest.mark.asyncio
async def test_release_renderer_closes_the_pump(clock):
    from bot_pipeline.runtime import RuntimeResources

    api = FakeDiscord()
    renderer, tasks = _renderer(api)
    resources = RuntimeResources(background_tasks=set(), close_browser=AsyncMock())
    resources.register_renderer(renderer)
    await renderer.stream_preview("A")
    await _until(lambda: api.log == [("reply", "A")])
    await renderer.stream_preview("AB")  # not due yet, dropped by the release
    await resources.release_renderer(renderer)
    await _until(lambda: not tasks)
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
    await _until(lambda: not tasks)
    assert api.log == expected_api.log
    assert api.log[-1] == ("edit", "-# 💭 メモ「notes」\n-# 💭 メモ「todo」")
    assert ("edit", "-# 🧠 計画 ×2\n-# 🔎 検証") in api.log
    assert not tasks


# ---------------------------------------------------------------------------
# Edit rate: never above the inline path (#151 B9 review)
# ---------------------------------------------------------------------------


def _calls_by_kind(log):
    scratch = [entry for entry in log if "メモ" in (entry[1] or "")]
    text = [entry for entry in log if entry not in scratch]
    return text, scratch


@pytest.mark.asyncio
async def test_two_alternating_kinds_never_exceed_the_inline_edit_rate(monkeypatch, clock):
    monkeypatch.setattr(bot_ui.LiveRenderer, "STREAM_FIRST_FOLLOWUP_S", 0.5)
    monkeypatch.setattr(bot_ui.LiveRenderer, "STREAM_EDIT_INTERVAL_S", 1.5)

    async def stream(decoupled: str):
        monkeypatch.setenv("STREAM_RENDER_DECOUPLED", decoupled)
        clock.now = 1000.0
        api = FakeDiscord()
        renderer, tasks = _renderer(api)
        for step in range(150):  # text and scratch deltas every 20 ms for 3 s
            clock.now = 1000.0 + step * 0.02
            await renderer.stream_preview(f"text {step}")
            await renderer.scratch_stream_preview("notes", f"line {step}", "write")
            if decoupled == "1":
                await _parked(renderer)
        await renderer.aclose()
        await _until(lambda: not tasks)
        return _calls_by_kind(api.log)

    inline_text, inline_scratch = await stream("0")
    pump_text, pump_scratch = await stream("1")
    # Per kind: the inline renders, plus at most the early follow-up and
    # the trailing edge. Rendering both kinds back to back never bypasses
    # either kind's window.
    assert len(pump_text) <= len(inline_text) + 2
    assert len(pump_scratch) <= len(inline_scratch) + 2
    assert len(pump_text) + len(pump_scratch) <= 8
    assert pump_text[0] == ("reply", "text 0") and pump_scratch[0][0] == "send"


@pytest.mark.asyncio
async def test_a_not_due_slot_never_holds_up_a_due_one_behind_it(clock):
    api = FakeDiscord()
    renderer, _tasks = _renderer(api)
    await renderer.stream_preview("A")
    await _until(lambda: api.log == [("reply", "A")])
    await _rendered(renderer, "text", 1)
    clock.now += 0.001
    await renderer.stream_preview("AB")  # not due: waits for its window
    await renderer.scratch_stream_preview("notes", "x", "write")  # first: due now
    await _until(lambda: len(api.log) == 2)
    assert api.log[1][0] == "send" and "notes" in api.log[1][1]
    await _parked(renderer)
    await _settle()
    assert ("edit", "AB") not in api.log
    await renderer.aclose()


@pytest.mark.asyncio
async def test_finalize_skips_a_not_due_preview_of_its_kind(clock):
    api = FakeDiscord()
    renderer, _tasks = _renderer(api)
    await renderer.plan_stream_preview("step one", "計画")
    await _until(lambda: len(api.log) == 1)
    await _rendered(renderer, "plan", 1)
    clock.now += 0.001
    await renderer.plan_stream_preview("step one and two", "計画")  # not due
    await _parked(renderer)
    await renderer.plan_finalize()
    await _until(lambda: len(api.log) == 2)
    # The collapse overwrites the preview at once: it is not rendered first.
    assert api.log[1] == ("edit", "-# 🧠 計画")
    await _until(lambda: renderer._plan_state["kind"] is None)  # collapse done
    assert renderer._cadence["plan"]["renders"] == 1
    clock.now += 0.001
    await renderer.plan_stream_preview("checking", "検証")  # not due either
    await renderer.plan_finalize()
    await _until(lambda: len(api.log) == 3)
    # Its label still reaches the summary.
    assert api.log[2] == ("edit", "-# 🧠 計画\n-# 🔎 検証")
    await _parked(renderer)
    await _settle()
    assert len(api.log) == 3
    await renderer.aclose()


@pytest.mark.asyncio
async def test_failing_render_does_not_retry_in_a_tight_loop(monkeypatch, clock):
    monkeypatch.setattr(bot_ui.LiveRenderer, "STREAM_FIRST_FOLLOWUP_S", 0.5)
    monkeypatch.setattr(bot_ui.LiveRenderer, "STREAM_EDIT_INTERVAL_S", 1.5)
    api = FakeDiscord()
    renderer, _tasks = _renderer(api)
    attempts: list[float] = []

    async def broken(*_args, **_kwargs):
        attempts.append(clock.now)
        raise RuntimeError("render bug")

    renderer.render_incremental = broken
    for step in range(101):  # deltas every 20 ms, 0 s to 2 s inclusive
        clock.now = 1000.0 + step * 0.02
        await renderer.stream_preview(f"text {step}")
        await _parked(renderer)
    del renderer.render_incremental
    # 0 s, 0.5 s, 2.0 s: the same windows as successful renders.
    assert len(attempts) == 3
    await renderer.aclose()


@pytest.mark.asyncio
async def test_callbacks_after_the_runtime_closed_are_dropped():
    api = FakeDiscord()

    def closing_track(coro, *, name=None):
        coro.close()
        raise RuntimeError("runtime resources are closing")

    renderer, _tasks = _renderer(api, track=closing_track)
    await renderer.stream_preview("A")  # must not raise into the model stream
    await renderer.plan_stream_preview("thinking", "計画")
    await renderer.plan_finalize()
    await renderer.scratch_stream_preview("notes", "x", "write")
    assert renderer._pump_closed and renderer._pump_task is None
    await renderer.settle_stream()
    await renderer.aclose()
    assert api.started == []


@pytest.mark.asyncio
async def test_settle_drops_every_queued_preview_and_waits_for_finalize(clock):
    api = FakeDiscord()
    renderer, _tasks = _renderer(api)
    api.gate.clear()
    await renderer.plan_stream_preview("step one", "計画")
    await _until(lambda: len(api.started) == 1)  # in flight
    await renderer.plan_finalize()
    await renderer.scratch_stream_preview("notes", "x", "write")
    await renderer.stream_preview("text")
    settle = asyncio.create_task(renderer.settle_stream())
    await _settle()
    assert not settle.done()  # waits for the in-flight post and the finalize
    api.gate.set()
    await asyncio.wait_for(settle, 10)
    assert api.log[0][0] == "send" and "step one" in api.log[0][1]
    assert api.log[1:] == [("edit", "-# 🧠 計画")]
    clock.now += 100
    renderer._pump_wake.set()
    await _parked(renderer)
    await _settle()
    assert len(api.log) == 2  # the scratch and text previews never render
    await renderer.aclose()


# ---------------------------------------------------------------------------
# Inline-path behaviour, re-covered with the pump on
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["plan", "scratch"])
async def test_deleted_live_preview_is_reposted(clock, kind):
    api = FakeDiscord()
    status = NS(reposition=AsyncMock())
    renderer, _tasks = _renderer(api, status=status)

    async def preview(text):
        if kind == "plan":
            await renderer.plan_stream_preview(text, "計画")
        else:
            await renderer.scratch_stream_preview("notes", text, "write")

    state = renderer._plan_state if kind == "plan" else renderer._scratch_state
    await preview("first")
    await _until(lambda: len(api.log) == 1)
    await _rendered(renderer, kind, 1)
    first = state["msg"]
    first.gone = True  # deleted by someone mid-stream
    clock.now += 100
    await preview("second")
    await _until(lambda: len(api.log) == 2)
    assert api.log[1][0] == "send" and "second" in api.log[1][1]  # re-posted
    assert state["msg"] is not first and state["msg"].content == api.log[1][1]
    held = renderer.held_message_ids()
    assert state["msg"].id in held and first.id not in held
    status.reposition.assert_awaited()
    await renderer.aclose()


@pytest.mark.asyncio
async def test_held_ids_cover_live_previews_and_delivered_content(clock):
    api = FakeDiscord()
    renderer, _tasks = _renderer(api)
    await renderer.stream_preview("draft")
    await renderer.plan_stream_preview("thinking", "計画")
    await renderer.scratch_stream_preview("notes", "x", "write")
    await _until(lambda: len(api.log) == 3)
    draft = renderer._draft_msgs[0]
    plan = renderer._plan_state["msg"]
    scratch = renderer._scratch_state["msg"]
    assert {draft.id, plan.id, scratch.id} <= renderer.held_message_ids()
    await renderer.settle_stream()
    await renderer.render_incremental("final answer", final=True)
    assert renderer._draft_msgs == []  # frozen into delivered content
    assert draft.id in renderer.held_message_ids()
    assert renderer.delivery_message_ids == [draft.id]
    await renderer.aclose()


@pytest.mark.asyncio
async def test_draft_growing_past_the_message_limit(clock):
    from utils.discord_helpers import split_message

    api = FakeDiscord()
    renderer, _tasks = _renderer(api, split_message=split_message)
    words = " ".join(f"word{i}" for i in range(600))  # ~4600 chars
    await renderer.stream_preview(words[:1000])
    await _until(lambda: len(api.log) == 1)
    await _rendered(renderer, "text", 1)
    clock.now += 100
    await renderer.stream_preview(words)
    await _until(lambda: len(renderer._draft_msgs) == 3)
    verbs = [verb for verb, _content in api.log]
    assert verbs == ["reply", "edit", "send", "send"]
    assert all(len(m.content) <= 2000 for m in renderer._draft_msgs)
    assert renderer.delivery_message_ids == [m.id for m in renderer._draft_msgs]
    await renderer.aclose()


@pytest.mark.asyncio
async def test_open_code_fence_streams_as_prose(clock):
    api = FakeDiscord()
    renderer, _tasks = _renderer(api)
    await renderer.stream_preview("intro\n```python\nprint(1)")
    await _until(lambda: len(api.log) == 1)
    assert api.log[0] == ("reply", "intro\n```python\nprint(1)")
    assert renderer._placeholder["msg"] is None  # code is text, not held
    await _rendered(renderer, "text", 1)
    clock.now += 100
    await renderer.stream_preview("intro\n```python\nprint(1)\n```\nafter")
    await _until(lambda: len(api.log) == 2)
    assert api.log[1] == ("edit", "intro\n```python\nprint(1)\n```\nafter")
    await renderer.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("status_reply", ["lands", "fails"])
async def test_first_post_while_the_background_status_reply_is_pending(status_reply):
    api = FakeDiscord()
    status_gate = asyncio.Event()
    track, tasks = _tracker()
    status_posts: list[FakeMessage] = []

    async def reply(content=None, **_kwargs):
        if content and content.startswith("⏳"):
            await status_gate.wait()
            if status_reply == "fails":
                raise discord.errors.HTTPException(NS(status=500, reason="boom"), "boom")
            api.next_id += 1
            posted = FakeMessage(api, api.next_id, content)
            status_posts.append(posted)
            return posted
        return await api.post("reply", content)

    async def send(content=None, **_kwargs):
        return await api.post("send", content)

    message = NS(id=333, channel=NS(id=222, send=send), reply=reply)
    status = bot_ui.StatusController(message, track_task=track)
    await status.initial_reply(was_queued=False, background=True)
    status.spin["on"] = True  # the animator itself is not needed here
    status.spin["start"] = time.monotonic()
    renderer, _ = _renderer(api, status=status, reply=reply, track=track)
    await renderer.stream_preview("Hi")
    await _until(lambda: api.log == [("reply", "Hi")])
    await _settle()
    assert not renderer._pump_idle.is_set()  # reposition waits for the status
    status_gate.set()
    await _until(lambda: renderer._pump_idle.is_set())
    if status_reply == "lands":
        # The spinner is re-posted below the content and the old one removed.
        assert [verb for verb, _content in api.log] == ["reply", "send"]
        assert status.status_msg is not status_posts[0]
        assert status_posts[0].deleted
    else:
        assert api.log == [("reply", "Hi")]
        assert status.status_msg is None
    status.spin["on"] = False
    await renderer.aclose()
    await status.close()
    await _until(lambda: not tasks)
