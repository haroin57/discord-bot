"""Per-turn ``[TURN_TIMING]`` line (#151, ADR-0071)."""

from __future__ import annotations

import asyncio
import contextvars
import logging
import time
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest

from services import turn_timing

LOGGER = "services.turn_timing"
ALLOWED_KEYS = set(turn_timing.MARK_ORDER) | {"rid", "api_calls", "first_draft_rest_ms"}


def _snowflake_now() -> int:
    return ((int(time.time() * 1000) - turn_timing.DISCORD_EPOCH_MS) << 22) | 7


def _lines(caplog) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == LOGGER and record.getMessage().startswith("[TURN_TIMING]")
    ]


def _fields(line: str) -> dict[str, str]:
    body = line.removeprefix("[TURN_TIMING] ")
    return dict(part.split("=", 1) for part in body.split())


def _run_in_fresh_context(fn):
    return contextvars.copy_context().run(fn)


@pytest.fixture
def timing_log(caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    return caplog


def test_arrival_from_snowflake_matches_discord_epoch():
    created_ms = 1_700_000_000_123
    snowflake = (created_ms - turn_timing.DISCORD_EPOCH_MS) << 22
    assert turn_timing.arrival_from_snowflake(snowflake) == created_ms / 1000


def test_mark_is_first_write_wins(monkeypatch):
    def body():
        token = turn_timing.begin(_snowflake_now())
        assert token is not None
        clock = iter([1000.0, 2000.0])
        monkeypatch.setattr(turn_timing.time, "monotonic", lambda: next(clock))
        turn_timing.mark("admitted")
        turn_timing.mark("admitted")
        turn_timing.record("first_draft_rest_ms", 12)
        turn_timing.record("first_draft_rest_ms", 99)
        timing = turn_timing.current()
        assert timing is not None
        assert timing.marks["admitted"] == 1000.0
        assert timing.values["first_draft_rest_ms"] == 12
        turn_timing.finish(token)

    _run_in_fresh_context(body)


def test_marks_are_noops_without_active_timing(timing_log):
    def body():
        assert turn_timing.current() is None
        turn_timing.mark("admitted")
        turn_timing.record("first_draft_rest_ms", 5)
        turn_timing.incr("api_calls")
        turn_timing.mark_when_done(MagicMock(), "recall_end")
        turn_timing.emit()
        turn_timing.finish(None)
        assert turn_timing.current() is None

    _run_in_fresh_context(body)
    assert _lines(timing_log) == []


def test_emit_logs_exactly_one_line_and_ignores_later_marks(timing_log):
    def body():
        token = turn_timing.begin(_snowflake_now())
        turn_timing.mark("admitted")
        turn_timing.incr("api_calls")
        turn_timing.incr("api_calls")
        turn_timing.emit()
        turn_timing.mark("late")
        turn_timing.emit()
        turn_timing.finish(token)
        assert turn_timing.current() is None

    _run_in_fresh_context(body)
    lines = _lines(timing_log)
    assert len(lines) == 1
    fields = _fields(lines[0])
    assert fields["api_calls"] == "2"
    assert "late" not in fields
    assert list(fields)[:3] == ["rid", "entry", "admitted"]
    assert list(fields)[-2:] == ["end", "api_calls"]


def test_finish_requires_the_named_mark(timing_log):
    def body():
        token = turn_timing.begin(_snowflake_now())
        turn_timing.finish(token, require="admitted")
        assert turn_timing.current() is None
        token = turn_timing.begin(_snowflake_now())
        turn_timing.mark("admitted")
        turn_timing.finish(token, require="admitted")

    _run_in_fresh_context(body)
    assert len(_lines(timing_log)) == 1


def test_flag_off_allocates_and_logs_nothing(monkeypatch, timing_log):
    monkeypatch.setenv("TURN_TIMING_LOG_ENABLED", "0")
    constructed = []
    monkeypatch.setattr(
        turn_timing, "TurnTiming", lambda *a: constructed.append(a) or None,
    )

    def body():
        token = turn_timing.begin(_snowflake_now())
        assert token is None
        turn_timing.mark("admitted")
        turn_timing.finish(token, require="admitted")

    _run_in_fresh_context(body)
    assert constructed == []
    assert _lines(timing_log) == []


def test_non_integer_message_id_is_ignored():
    def body():
        assert turn_timing.begin(MagicMock()) is None
        assert turn_timing.begin(None) is None
        assert turn_timing.current() is None

    _run_in_fresh_context(body)


@pytest.mark.asyncio
async def test_task_and_thread_inherit_the_turn_timing(timing_log):
    async def body():
        token = turn_timing.begin(_snowflake_now())

        async def child():
            turn_timing.mark("recall_start")

        await asyncio.create_task(child())
        await asyncio.to_thread(turn_timing.mark, "prep_start")
        await asyncio.to_thread(turn_timing.mark, "first_thinking_delta")

        async def done_soon():
            await asyncio.sleep(0)

        recall = asyncio.create_task(done_soon())
        turn_timing.mark_when_done(recall, "recall_end")
        await recall
        await asyncio.sleep(0)
        turn_timing.finish(token)

    await asyncio.create_task(body())
    fields = _fields(_lines(timing_log)[0])
    for name in ("recall_start", "recall_end", "prep_start", "first_thinking_delta"):
        assert name in fields
        int(fields[name])


@pytest.mark.asyncio
async def test_httpx_hooks_count_messages_calls_only(timing_log):
    import httpx

    def request(method: str, url: str) -> httpx.Request:
        return httpx.Request(method, url)

    messages = request("POST", "https://api.example.test/v1/messages?beta=true")
    other = request("POST", "https://api.example.test/v1/messages/count_tokens")
    profile = request("GET", "https://api.example.test/api/oauth/profile")

    async def body():
        # Outside a turn the hooks do nothing.
        await turn_timing.httpx_request_hook(messages)
        token = turn_timing.begin(_snowflake_now())
        for item in (messages, other, profile, messages):
            await turn_timing.httpx_request_hook(item)
        await turn_timing.httpx_response_hook(httpx.Response(200, request=other))
        assert "first_byte" not in turn_timing.current().marks
        await turn_timing.httpx_response_hook(httpx.Response(200, request=messages))
        turn_timing.finish(token)

    await asyncio.create_task(body())
    fields = _fields(_lines(timing_log)[0])
    assert fields["api_calls"] == "2"
    assert "prep_end" in fields and "first_byte" in fields


def test_shared_oauth_client_carries_the_timing_hooks():
    from services import oauth_manager

    client = oauth_manager._make_http_client_with_hook()
    try:
        assert turn_timing.httpx_request_hook in client.event_hooks["request"]
        assert turn_timing.httpx_response_hook in client.event_hooks["response"]
    finally:
        asyncio.run(client.aclose())


def test_line_carries_durations_only_never_ids(timing_log):
    message_id = _snowflake_now()

    def body():
        token = turn_timing.begin(message_id)
        for name in turn_timing.MARK_ORDER:
            turn_timing.mark(name)
        turn_timing.record("first_draft_rest_ms", 40)
        turn_timing.incr("api_calls")
        turn_timing.finish(token)

    _run_in_fresh_context(body)
    line = _lines(timing_log)[0]
    assert str(message_id) not in line
    fields = _fields(line)
    assert set(fields) <= ALLOWED_KEYS
    for key, value in fields.items():
        if key != "rid":
            int(value)
    # A fresh snowflake: every mark is a small positive offset from arrival.
    assert 0 <= int(fields["entry"]) < 60_000


# ---------------------------------------------------------------------------
# One turn through the real on_message pipeline (tests/_e2e_harness.py).
# ---------------------------------------------------------------------------


@pytest.fixture
def harness_bot(monkeypatch):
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

    bot_user = MagicMock()
    bot_user.id = BOT_USER_ID
    with patch.object(
        type(bot.bot), "user", new_callable=PropertyMock, return_value=bot_user,
    ):
        yield capture


@pytest.mark.asyncio
async def test_one_turn_through_on_message_logs_exactly_one_line(harness_bot, timing_log):
    from tests._e2e_harness import ADMIN_ID, CHANNEL_ID, WAKE_KEYWORD, drive

    message_id = _snowflake_now()
    result = await drive(
        harness_bot,
        author_id=ADMIN_ID,
        content=f"{WAKE_KEYWORD} timing probe",
        message_id=message_id,
    )
    assert result.reached
    lines = _lines(timing_log)
    assert len(lines) == 1
    fields = _fields(lines[0])
    for name in ("entry", "admitted", "fifo_acquired", "staged", "recall_start", "end"):
        assert name in fields
    assert set(fields) <= ALLOWED_KEYS
    assert str(message_id) not in lines[0]
    assert str(CHANNEL_ID) not in fields.values()
    assert str(ADMIN_ID) not in fields.values()


@pytest.mark.asyncio
async def test_unaddressed_message_logs_no_line(harness_bot, timing_log):
    from tests._e2e_harness import ADMIN_ID, drive

    result = await drive(
        harness_bot, author_id=ADMIN_ID, content="not for the bot",
        message_id=_snowflake_now(),
    )
    assert not result.reached
    assert _lines(timing_log) == []


# ---------------------------------------------------------------------------
# Review follow-ups: clock steps, concurrency, failure paths, hook robustness.
# ---------------------------------------------------------------------------


def test_a_wall_clock_step_does_not_distort_the_intervals(monkeypatch, timing_log):
    def body():
        token = turn_timing.begin(_snowflake_now())
        real_time = time.time
        # An NTP step one hour back after begin(): intervals use monotonic.
        monkeypatch.setattr(turn_timing.time, "time", lambda: real_time() - 3600)
        turn_timing.mark("admitted")
        turn_timing.finish(token)

    _run_in_fresh_context(body)
    fields = _fields(_lines(timing_log)[0])
    entry = int(fields["entry"])
    assert 0 <= entry < 60_000
    assert 0 <= int(fields["admitted"]) - entry < 5_000
    assert 0 <= int(fields["end"]) - int(fields["admitted"]) < 5_000


@pytest.mark.asyncio
async def test_concurrent_turns_on_one_shared_client_count_their_own_calls(timing_log):
    import httpx

    release = asyncio.Event()
    all_in_flight = asyncio.Event()
    seen: list[object] = []

    async def handler(request):
        seen.append(request)
        if len(seen) == 4:
            all_in_flight.set()
        await release.wait()
        return httpx.Response(200, json={})

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        event_hooks={
            "request": [turn_timing.httpx_request_hook],
            "response": [turn_timing.httpx_response_hook],
        },
    )

    async def turn(calls: int, started: asyncio.Event):
        token = turn_timing.begin(_snowflake_now())
        posts = [
            asyncio.create_task(client.post("https://api.example.test/v1/messages"))
            for _ in range(calls)
        ]
        started.set()
        await asyncio.gather(*posts)
        turn_timing.finish(token)

    try:
        started = [asyncio.Event(), asyncio.Event()]
        turns = [
            asyncio.create_task(turn(1, started[0])),
            asyncio.create_task(turn(3, started[1])),
        ]
        # Both turns' requests are in flight on the one client at once.
        await asyncio.wait_for(all_in_flight.wait(), timeout=10)
        release.set()
        await asyncio.gather(*turns)
    finally:
        await client.aclose()
    counts = sorted(_fields(line)["api_calls"] for line in _lines(timing_log))
    assert counts == ["1", "3"]


@pytest.mark.asyncio
async def test_background_task_marking_after_emit_leaves_the_line_unchanged(timing_log):
    later = asyncio.Event()
    late_task: list[asyncio.Task] = []

    async def body():
        token = turn_timing.begin(_snowflake_now())

        async def outlives_the_turn():
            await later.wait()
            turn_timing.mark("first_draft_sent")
            turn_timing.incr("api_calls")
            turn_timing.record("first_draft_rest_ms", 5)
            turn_timing.emit()

        late_task.append(asyncio.create_task(outlives_the_turn()))
        turn_timing.mark("admitted")
        turn_timing.finish(token)

    await asyncio.create_task(body())
    before = _lines(timing_log)
    later.set()
    await late_task[0]
    assert _lines(timing_log) == before and len(before) == 1
    fields = _fields(before[0])
    assert "first_draft_sent" not in fields
    assert "api_calls" not in fields and "first_draft_rest_ms" not in fields


@pytest.mark.asyncio
async def test_hooks_never_raise_on_malformed_requests_or_responses(timing_log):
    import httpx

    async def body():
        token = turn_timing.begin(_snowflake_now())
        await turn_timing.httpx_request_hook(object())  # no url, no method
        await turn_timing.httpx_request_hook(MagicMock(method="POST", url=None))
        await turn_timing.httpx_response_hook(object())
        # httpx raises RuntimeError when a response has no request attached.
        await turn_timing.httpx_response_hook(httpx.Response(200))
        turn_timing.finish(token)

    await asyncio.create_task(body())
    fields = _fields(_lines(timing_log)[0])
    assert "api_calls" not in fields and "first_byte" not in fields


@pytest.mark.asyncio
async def test_exception_inside_on_message_still_logs_one_line(
    harness_bot, timing_log, monkeypatch,
):
    from tests._e2e_harness import ADMIN_ID, WAKE_KEYWORD, ensure_bot_module, make_message

    bot = ensure_bot_module()

    async def broken_initial_reply(*_args, **_kwargs):
        raise RuntimeError("status reply failed")

    monkeypatch.setattr(bot.bot_ui.StatusController, "initial_reply", broken_initial_reply)
    message = make_message(
        author_id=ADMIN_ID, content=f"{WAKE_KEYWORD} boom", message_id=_snowflake_now(),
    )
    with pytest.raises(RuntimeError, match="status reply failed"):
        await bot.bot.on_message(message)
    lines = _lines(timing_log)
    assert len(lines) == 1
    assert "admitted" in _fields(lines[0])


@pytest.mark.asyncio
async def test_cancelled_turn_still_logs_one_line(harness_bot, timing_log, monkeypatch):
    from tests._e2e_harness import ADMIN_ID, WAKE_KEYWORD, ensure_bot_module, make_message

    bot = ensure_bot_module()
    entered = asyncio.Event()

    async def stuck(*_args, **_kwargs):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr("bot.call_with_tools", stuck)
    message = make_message(
        author_id=ADMIN_ID, content=f"{WAKE_KEYWORD} cancel me", message_id=_snowflake_now(),
    )
    turn = asyncio.create_task(bot.bot.on_message(message))
    await asyncio.wait_for(entered.wait(), timeout=5)
    turn.cancel()
    await asyncio.gather(turn, return_exceptions=True)
    lines = _lines(timing_log)
    assert len(lines) == 1
    fields = _fields(lines[0])
    assert "admitted" in fields and "end" in fields
