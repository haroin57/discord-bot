"""#145: long-lived per-channel / per-user structures stay bounded.

Each test drives many distinct channels / users / turns through the real
helper and asserts the structure's size (or the live object count) does not
grow with the number of keys ever seen. Time is faked, never slept on.
"""

import asyncio
import contextlib
import gc
import sys
from types import SimpleNamespace as NS

import pytest

N = 300


# ---------------------------------------------------------------------------
# compaction._compact_locks
# ---------------------------------------------------------------------------
async def test_compaction_locks_released_after_use(monkeypatch):
    from services.claude_api import compaction

    monkeypatch.setattr(compaction, "_compact_locks", type(compaction._compact_locks)())
    for channel_id in range(N):
        async with compaction._channel_lock(channel_id):
            pass
    gc.collect()
    assert len(compaction._compact_locks) == 0


async def test_compaction_lock_shared_while_held(monkeypatch):
    from services.claude_api import compaction

    monkeypatch.setattr(compaction, "_compact_locks", type(compaction._compact_locks)())
    order: list[str] = []
    release = asyncio.Event()

    async def holder():
        async with compaction._channel_lock(7):
            order.append("holder-in")
            await release.wait()
            order.append("holder-out")

    async def waiter():
        async with compaction._channel_lock(7):
            order.append("waiter-in")

    first = asyncio.create_task(holder())
    await asyncio.sleep(0)
    second = asyncio.create_task(waiter())
    await asyncio.sleep(0)
    assert order == ["holder-in"]  # the waiter got the same lock and blocks
    release.set()
    await asyncio.gather(first, second)
    assert order == ["holder-in", "holder-out", "waiter-in"]


# ---------------------------------------------------------------------------
# guild_context._hydrate_locks
# ---------------------------------------------------------------------------
async def test_hydrate_locks_released_after_use(monkeypatch):
    from services import guild_context

    monkeypatch.setattr(guild_context, "_hydrated", {})
    monkeypatch.setattr(
        guild_context, "_hydrate_locks", type(guild_context._hydrate_locks)()
    )
    hidden = NS(view_channel=False, read_message_history=False)
    for guild_id in range(1, N + 1):
        guild = NS(id=guild_id, text_channels=[], threads=[])
        channel = NS(id=guild_id * 10, guild=guild, permissions_for=lambda m: hidden)
        message = NS(id=1, guild=guild, channel=channel, author=NS(id=30))
        await guild_context._hydrate_visible(message)
    gc.collect()
    assert len(guild_context._hydrate_locks) == 0


# ---------------------------------------------------------------------------
# session_store freshness / sticky pins
# ---------------------------------------------------------------------------
@pytest.fixture
def session_store(monkeypatch):
    from services.claude_api import session_store as ss

    clock = NS(now=1_000_000.0)
    monkeypatch.setattr(ss, "_session_timestamps", {})
    monkeypatch.setattr(ss, "_session_sticky_model", {})
    monkeypatch.setattr(ss, "time", NS(time=lambda: clock.now))
    return ss, clock


def test_session_freshness_maps_stay_bounded(session_store):
    ss, clock = session_store
    step = ss.SESSION_TTL_S / 10
    for channel_id in range(N):
        ss._record_sticky_model(channel_id, "opus", 42)
        ss._record_session_time(channel_id, 42)
        clock.now += step
    # Only keys touched within the last TTL survive (~10), not all N.
    assert len(ss._session_timestamps) <= 11
    assert len(ss._session_sticky_model) <= 11
    assert ss._is_session_fresh(N - 1, 42)
    assert ss._get_sticky_model(N - 1, 42) == "opus"


def test_in_flight_sticky_pin_survives_other_channels(session_store):
    ss, clock = session_store
    # Turn on channel 1 started with no fresh timestamp and pinned mid-turn.
    ss._record_sticky_model(1, "opus", 42)
    # Another channel's turn ends meanwhile and sweeps.
    ss._record_session_time(2, 42)
    # Channel 1's turn ends: the pin it made is still there.
    ss._record_session_time(1, 42)
    assert ss._get_sticky_model(1, 42) == "opus"


# ---------------------------------------------------------------------------
# mem0 priming buffer / top-entities cache
# ---------------------------------------------------------------------------
def test_priming_buffer_drops_lapsed_keys(monkeypatch):
    from services.mem0 import priming

    clock = NS(now=0.0)
    monkeypatch.setattr(priming, "_buffer", {})
    monkeypatch.setattr(priming, "time", NS(monotonic=lambda: clock.now))
    step = priming._PRIMING_TTL_SEC / 10
    for channel_id in range(N):
        priming.touch("u1", channel_id, [1, 2])
        clock.now += step
    assert len(priming._buffer) <= 11
    clock.now -= step
    assert priming.get_primed_entities("u1", N - 1) == {1, 2}


def test_top_entities_cache_drops_expired(monkeypatch):
    from services.mem0 import graph

    clock = NS(now=0.0)

    @contextlib.contextmanager
    def fake_conn():
        yield NS(execute=lambda *a: NS(fetchall=lambda: [{"canonical_name": "x"}]))

    monkeypatch.setattr(graph, "_top_entities_cache", {})
    monkeypatch.setattr(graph, "_conn", fake_conn)
    monkeypatch.setattr(graph, "time", NS(time=lambda: clock.now))
    for user_id in range(N):
        assert graph.get_top_entities(f"user-{user_id}") == ["x"]
        clock.now += graph._TOP_ENTITIES_TTL_SEC / 10
    assert len(graph._top_entities_cache) <= 11


# ---------------------------------------------------------------------------
# second_opinion: per-call OpenAI clients are closed
# ---------------------------------------------------------------------------
class _FakeOpenAI:
    opened = 0
    closed = 0

    def __init__(self, **kwargs):
        type(self).opened += 1
        reply = NS(choices=[NS(message=NS(content=" ok "))])

        async def create(**kw):
            return reply

        self.chat = NS(completions=NS(create=create))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        type(self).closed += 1


async def test_second_opinion_clients_are_closed(monkeypatch):
    from services.claude_api import second_opinion as so

    monkeypatch.setitem(sys.modules, "openai", NS(AsyncOpenAI=_FakeOpenAI))
    monkeypatch.setattr(so, "_gemini_key", lambda: "k")
    monkeypatch.setattr(
        so, "_deepseek_client_config", lambda: ({"api_key": "k"}, "deepseek-chat")
    )
    _FakeOpenAI.opened = _FakeOpenAI.closed = 0
    for _ in range(5):
        assert await so._ask_openai_via_api("q") == "ok"
        assert await so._ask_gemini_via_api("q") == "ok"
        assert await so._ask_deepseek("q") == "ok"
    assert _FakeOpenAI.opened == 15
    assert _FakeOpenAI.closed == 15
