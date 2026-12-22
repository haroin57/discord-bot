"""Per-message effort routing and markers (ADR-0079, B5)."""

from __future__ import annotations

import copy
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import anthropic
import httpx
import pytest

import config
from bot_pipeline import model as bot_model
from services import effort_markers as em
from services import session
from services.claude_api import router
from services.claude_api.message_codec import _normalize_history_for_api
from services.claude_api.microcompact import (
    microcompact_tool_results,
    reanchor_microcompact,
    sticky_microcompact,
)
from services.claude_api.request_shape import (
    _build_stream_kwargs_impl,
    _inject_cache_breakpoints,
)
from services.claude_api.stall import StallWatchdog
from services.claude_api.tool_loop import run_agent_loop

CHANNEL = 100000000000180
SUPPORTED = "claude-opus-5-5"
LOW = {"role": "system", "content": [], "output_config": {"effort": "low"}}
MEDIUM = {"role": "system", "content": [], "output_config": {"effort": "medium"}}
HIGH = {"role": "system", "content": [], "output_config": {"effort": "high"}}


@pytest.fixture(autouse=True)
def _state(tmp_state_dir, monkeypatch):
    for name in (
        "HISTORY_PERSIST_SENT_USER_TURN",
        "CLAUDE_API_REPLAY_EXTRA_ROWS",
        "MICROCOMPACT_ON_REANCHOR",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config, "EFFORT_ROUTER_ENABLED", False)
    monkeypatch.setattr(config, "CLAUDE_EFFORT", "medium")
    monkeypatch.setattr(em, "_disabled_reason", None)


def enable(monkeypatch) -> None:
    monkeypatch.setattr(config, "EFFORT_ROUTER_ENABLED", True)


def persist(
    raw: str, *, effort=None, api_messages=None, reply: str = "ok",
    channel: int = CHANNEL,
) -> None:
    user, assistant = session.build_compact_history_entries(
        raw, raw, reply, author="alice", author_id="111",
        api_messages=api_messages, effort=effort,
    )
    session.append_jsonl(channel, user)
    session.append_jsonl(channel, assistant)


def replay():
    return session.load_api_replay_channel(CHANNEL)


def wire(messages: list[dict]) -> bytes:
    return json.dumps(messages, ensure_ascii=False, sort_keys=True).encode("utf-8")


def checks(text: str, **kw) -> dict[str, bool]:
    kw.setdefault("has_attachments", False)
    kw.setdefault("max_chars", 200)
    return router.effort_route_checks(text, user_id=111, **kw)


# --- router conditions -------------------------------------------------------


def test_plain_short_turn_routes_low():
    assert all(checks("おはよう").values())
    assert router.route_effort(
        "おはよう", has_attachments=False, user_id=111, max_chars=200,
    ) == "low"
    assert router.route_effort(
        "おはよう", has_attachments=False, max_chars=200, low_effort="medium",
    ) == "medium"


@pytest.mark.parametrize(
    ("text", "kw", "failed"),
    [
        ("おはよう", {"has_attachments": True}, "no_attachments"),
        ("あ" * 201, {}, "short"),
        ("これまとめて", {}, "plain"),
        ("どう思う", {}, "plain"),
        ("ニュース見た", {}, "no_mcp"),
        ("配当きた", {}, "no_invest"),
        ("前に話したやつ", {}, "no_recall"),
        ("おはよう", {"tier": router.TIER_DELIBERATE}, "not_deliberate"),
    ],
)
def test_each_condition_blocks_the_low_level(text, kw, failed):
    result = checks(text, **kw)
    assert result[failed] is False
    assert router.route_effort(
        text, user_id=111, **{"has_attachments": False, "max_chars": 200, **kw},
    ) is None


def test_max_chars_is_inclusive():
    assert checks("あ" * 200)["short"] is True
    assert checks("あ" * 10, max_chars=9)["short"] is False


# --- pipeline wiring ---------------------------------------------------------


def model_input(**kw) -> bot_model.ModelInput:
    values = dict(
        bot=None, message=SimpleNamespace(author=SimpleNamespace(id=111)),
        status=None, job=None, prompt="p", sessions={}, provider="claude",
        caller_is_admin=True, is_thread=False, raw_user_text="おはよう",
        image_paths=[], text_attachments=[], arbitrary_attachments=[],
        forced_model=None, forced_effort=None, active_skill_prompt="",
        tier_overrides={},
    )
    values.update(kw)
    return bot_model.ModelInput(**values)


def test_pipeline_routes_only_when_enabled(monkeypatch, caplog):
    assert bot_model._route_effort(model_input(), None) is None
    enable(monkeypatch)
    with caplog.at_level(logging.INFO, logger="bot_pipeline.model"):
        assert bot_model._route_effort(model_input(), None) == "low"
    line = next(r.getMessage() for r in caplog.records if "effort_router" in r.getMessage())
    assert "level=low" in line and "no_mcp=True" in line
    assert "おはよう" not in line  # sizes and booleans only
    assert bot_model._route_effort(model_input(image_paths=["/tmp/x.png"]), None) is None
    assert bot_model._route_effort(model_input(), "deliberate") is None


def test_pipeline_skips_codex_and_effort_override(monkeypatch):
    enable(monkeypatch)
    monkeypatch.setattr(
        router, "effort_route_checks",
        MagicMock(side_effect=AssertionError("router consulted")),
    )
    assert bot_model._route_effort(model_input(provider="codex"), None) is None
    assert bot_model._route_effort(model_input(forced_effort="high"), None) is None


def test_pipeline_rejects_unknown_low_level(monkeypatch):
    enable(monkeypatch)
    monkeypatch.setattr(config, "EFFORT_ROUTER_LOW_EFFORT", "tiny")
    assert bot_model._route_effort(model_input(), None) is None


def test_effort_override_wins_over_router_and_replayed_level():
    assert em.requested_effort("high", "low") == "high"
    assert em.requested_effort(None, "low") == "low"
    assert em.requested_effort("bogus", None) is None
    # Replay left "low" in force; a /effort high turn must put "high" back.
    assert em.live_marker("low", "high") == HIGH
    assert em.live_marker("high", "high") is None


# --- the marker rule ---------------------------------------------------------


def test_next_marker_rule():
    assert em.next_effort_marker("medium", "low", "medium") == ("low", "low")
    assert em.next_effort_marker("low", "low", "medium") == (None, "low")
    assert em.next_effort_marker("low", None, "medium") == ("medium", "medium")
    assert em.next_effort_marker("medium", None, "medium") == (None, "medium")


def test_replay_places_and_restores_markers(monkeypatch):
    enable(monkeypatch)
    persist("one", effort="low")
    persist("two", effort="low")
    persist("three")
    persist("four", effort="high")
    persist("five", effort="bogus")
    loaded = replay()
    shape = [
        m["output_config"]["effort"] if em.is_effort_marker(m) else m["role"]
        for m in loaded[0]
    ]
    assert shape == [
        "user", "low", "assistant",
        "user", "assistant",
        "user", "medium", "assistant",
        "user", "high", "assistant",
        "user", "medium", "assistant",
    ]
    assert loaded.effort_current == "medium"


# --- flag off ----------------------------------------------------------------


def test_flag_off_ignores_stored_levels_and_writes_none(monkeypatch):
    persist("one", effort="low")
    persist("two")
    with_field = replay()
    assert not em.has_effort_markers(with_field[0])
    assert with_field.effort_current is None
    user, _assistant = session.build_compact_history_entries("x", "x", "y")
    assert "effort" not in user
    persist("one", channel=CHANNEL + 1)
    persist("two", channel=CHANNEL + 1)
    without_field = session.load_api_replay_channel(CHANNEL + 1)
    assert wire(with_field[0]) == wire(without_field[0])


def test_flag_off_request_shape_is_unchanged():
    messages = [{"role": "user", "content": "hi"}]
    kwargs = _request(SUPPORTED, messages)
    assert "mid-conversation-output-config-2026-07-01" not in kwargs["betas"]
    assert kwargs["messages"] == messages
    # A stray marker never reaches the wire while markers are off.
    stray = _request(SUPPORTED, messages + [dict(LOW)])
    assert stray["messages"] == messages
    assert stray["betas"] == kwargs["betas"]


@pytest.mark.asyncio
async def test_flag_off_agent_loop_history_is_unchanged(watchdog):
    client, calls = _client(_end("done"))
    history: list[dict] = []
    await _loop("hi", history, client, watchdog)
    assert [m["role"] for m in history] == ["user", "assistant"]
    assert not em.has_effort_markers(calls[0]["messages"])


# --- request shape -----------------------------------------------------------


def _request(model: str, messages: list[dict]) -> dict:
    return _build_stream_kwargs_impl(
        current_model=model, cached_system=[], messages=messages, extra_betas=[],
        output_config_override=None, refusal_fallback_model=None, tools_for_api=[],
        extra_headers=None, fallback_used=False, server_side_fallback_enabled=False,
    )


def test_beta_only_with_a_marker_on_a_supported_model(monkeypatch):
    enable(monkeypatch)
    beta = em.MID_CONVERSATION_OUTPUT_CONFIG_BETA
    messages = [{"role": "user", "content": "hi"}, dict(LOW)]
    sent = _request(SUPPORTED, messages)
    assert sent["messages"] == messages
    assert sent["betas"].count(beta) == 1
    plain = _request(SUPPORTED, messages[:1])
    assert beta not in plain["betas"]
    assert sent["output_config"] == plain["output_config"]  # top level never varies
    old = _request("claude-opus-4-8", messages)
    assert old["messages"] == messages[:1] and beta not in old["betas"]


def test_supported_model_names():
    assert em.supports_per_message_effort("claude-fable-5-2")
    assert em.supports_per_message_effort("claude-opus-5-5")
    assert em.supports_per_message_effort("claude-sonnet-5-5-20261101")
    assert not em.supports_per_message_effort("claude-opus-4-8")
    assert not em.supports_per_message_effort("claude-fable-5-20260701")
    assert not em.supports_per_message_effort(None)


def test_normalize_keeps_the_marker_and_breakpoints_skip_it():
    history = [
        {"role": "user", "content": "a"}, dict(LOW),
        {"role": "assistant", "content": "b"},
        {"role": "user", "content": "c"}, dict(MEDIUM),
    ]
    normalized = _normalize_history_for_api(history)
    assert normalized[1] == LOW and normalized[4] == MEDIUM
    marked = _inject_cache_breakpoints(normalized)
    assert marked[1] == LOW and marked[4] == MEDIUM
    assert "cache_control" in marked[0]["content"][-1]
    assert "cache_control" in marked[3]["content"][-1]


# --- survival under the replay transforms -----------------------------------


def _tool_turn(tool_id: str, name: str = "Read") -> list[dict]:
    return [
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": tool_id, "name": name, "input": {}},
        ]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tool_id, "content": "x" * 400},
        ]},
        {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
    ]


def _effort_positions(messages: list[dict]) -> list[tuple[int, str]]:
    return [
        (i, m["output_config"]["effort"])
        for i, m in enumerate(messages) if em.is_effort_marker(m)
    ]


def test_sanitize_and_prune_keep_the_marker_with_its_user_turn(monkeypatch):
    enable(monkeypatch)
    persist("one", effort="low")
    # An expansion that sanitizes to nothing falls back to display text.
    session.append_jsonl(CHANNEL, {"role": "user", "content": "two", "effort": "high"})
    session.append_jsonl(CHANNEL, {
        "role": "assistant", "content": "shown",
        "api_messages": [{"role": "assistant", "content": [{"type": "text", "text": None}]}],
    })
    # An orphan tool_use is pruned; a stray stored marker is dropped.
    session.append_jsonl(CHANNEL, {"role": "user", "content": "three"})
    session.append_jsonl(CHANNEL, {
        "role": "assistant", "content": "shown",
        "api_messages": [
            dict(LOW),
            {"role": "assistant", "content": [
                {"type": "text", "text": "t"},
                {"type": "tool_use", "id": "orphan", "name": "Read", "input": {}},
            ]},
        ],
    })
    messages = replay()[0]
    assert [m["content"] if m["role"] == "user" else m["role"] for m in messages] == [
        "[発言者: alice]\none", "system", "assistant",
        "two", "system", "assistant",
        "three", "system", "assistant",
    ]
    assert _effort_positions(messages) == [(1, "low"), (4, "high"), (7, "medium")]
    assert messages[-1]["content"] == [{"type": "text", "text": "t"}]


def test_summary_fold_drops_folded_markers(monkeypatch):
    enable(monkeypatch)
    persist("one", effort="low")
    persist("two", effort="high")
    session.append_jsonl(CHANNEL, {
        "role": "user", "content": "SUMMARY", "is_compact_summary": True,
        "keep_tail_rows": 2,
    })
    persist("three")
    messages = replay()[0]
    users = [m["content"] for m in messages if m["role"] == "user"]
    assert users == ["SUMMARY", "[発言者: alice]\ntwo", "[発言者: alice]\nthree"]
    assert [e for _, e in _effort_positions(messages)] == ["high", "medium"]


def test_microcompact_keeps_markers_in_place(monkeypatch):
    enable(monkeypatch)
    for i in range(4):
        persist(f"turn {i}", effort="low" if i % 2 == 0 else None,
                api_messages=_tool_turn(f"t{i}"))
    messages = replay()[0]
    before = _effort_positions(messages)
    assert before
    cleared, saved = microcompact_tool_results(
        messages, gap_minutes=120, gap_threshold_min=60, keep_recent=1,
    )
    assert saved > 0 and _effort_positions(cleared) == before
    sticky, _ = sticky_microcompact(
        CHANNEL, messages, gap_minutes=120, gap_threshold_min=60, keep_recent=1,
    )
    assert _effort_positions(sticky) == before
    forced, _ = reanchor_microcompact(CHANNEL, messages, keep_recent=1)
    assert _effort_positions(forced) == before


def test_stable_window_keeps_markers_stable(monkeypatch):
    enable(monkeypatch)
    monkeypatch.setattr(session, "MAX_MESSAGES_PER_CHANNEL", 2)
    monkeypatch.setenv("CLAUDE_API_REPLAY_EXTRA_ROWS", "2")
    for i in range(3):
        persist(f"turn {i}", effort="low" if i == 1 else None)
    first = replay()[0]
    second = replay()[0]
    assert wire(first) == wire(second)
    assert em.has_effort_markers(first)


def test_fix_history_integrity_drops_marker_with_its_turn():
    history = [
        {"role": "user", "content": "a"}, dict(LOW),
        {"role": "assistant", "content": "b"},
        {"role": "user", "content": "c"}, dict(MEDIUM),
    ]
    session.fix_history_integrity(history)
    assert history == [
        {"role": "user", "content": "a"}, dict(LOW),
        {"role": "assistant", "content": "b"},
    ]
    plain = [{"role": "user", "content": "a"}]
    session.fix_history_integrity(plain)
    assert plain == []


# --- live turn vs replay (agent loop) ----------------------------------------


@pytest.fixture
async def watchdog():
    async with StallWatchdog(
        channel_id=1, status_callback=None,
        stall_threshold_s=999, idle_timeout_s=999, poll_interval_s=10,
    ) as wd:
        yield wd


class _Stream:
    def __init__(self, final=None, exc: BaseException | None = None):
        self._final = final
        self._exc = exc

    async def __aenter__(self):
        if self._exc is not None:
            raise self._exc
        return self

    async def __aexit__(self, *_):
        return False

    def __aiter__(self):
        return self._events()

    async def _events(self):
        return
        yield  # pragma: no cover

    async def get_final_message(self):
        return self._final


def _block(type_, **kw):
    return SimpleNamespace(type=type_, **kw)


def _end(text: str):
    return _Stream(SimpleNamespace(
        content=[_block("text", text=text)], stop_reason="end_turn",
    ))


def _tool_use(tool_id: str):
    return _Stream(SimpleNamespace(
        content=[_block("tool_use", id=tool_id, name="Read", input={})],
        stop_reason="tool_use",
    ))


def _client(*streams):
    calls: list[dict] = []
    queue = list(streams)
    client = MagicMock()

    def stream(**kwargs):
        calls.append(copy.deepcopy({
            "messages": kwargs["messages"], "betas": kwargs["betas"],
        }))
        return queue.pop(0)

    client.beta.messages.stream = stream
    return client, calls


def _without_cache_control(messages: list[dict]) -> list[dict]:
    out = []
    for message in messages:
        content = message["content"]
        if isinstance(content, list):
            content = [
                {k: v for k, v in block.items() if k != "cache_control"}
                for block in content
            ]
        out.append({**message, "content": content})
    return out


async def _loop(prompt, history, client, watchdog, *, prior=0, execute_tool=None):
    return await run_agent_loop(
        prompt, CHANNEL, history=history, system_prompt="sys",
        tools_for_api=[{"name": "Read", "description": "", "input_schema": {}}],
        can_use_tool=lambda *_: (True, ""),
        execute_tool=execute_tool or AsyncMock(return_value="ok"),
        max_turns=5, stall_watchdog=watchdog, api_client=client, model=SUPPORTED,
        extra_betas=[], prior_turns=prior,
    )


async def _live_turn(prompt: str, level, watchdog, tool_id: str):
    loaded = replay()
    prior = list(loaded[0])
    history = list(prior)
    client, calls = _client(_tool_use(tool_id), _end("done"))
    marker = em.live_marker(loaded.effort_current, level)
    result = await em.with_live_marker(
        marker, _loop(prompt, history, client, watchdog, prior=len(prior)),
    )
    assert em.live_effort_marker.get() is None
    new_turns = history[len(prior):]
    # Same filter as the provider's persist step.
    api_messages = [m for m in new_turns[1:] if not em.is_effort_marker(m)] or None
    user, assistant = session.build_compact_history_entries(
        prompt, prompt, result.text, author="alice", author_id="111",
        api_messages=api_messages, sent_user_content=prompt, effort=level,
    )
    session.append_jsonl(CHANNEL, user)
    session.append_jsonl(CHANNEL, assistant)
    return new_turns, calls


@pytest.mark.asyncio
async def test_live_turns_replay_byte_for_byte(monkeypatch, watchdog):
    enable(monkeypatch)
    monkeypatch.setenv("HISTORY_PERSIST_SENT_USER_TURN", "1")
    live_a, calls_a = await _live_turn("first", "low", watchdog, "ta")
    live_b, calls_b = await _live_turn("second", None, watchdog, "tb")
    # The marker sits right after the live user turn, on every API call of
    # that turn, with no cache_control, and the beta rides along.
    assert live_a[1] == LOW and live_b[1] == MEDIUM
    for call, marker in ((calls_a[1], LOW), (calls_b[1], MEDIUM)):
        index = call["messages"].index(marker)
        assert call["messages"][index - 1]["role"] == "user"
        assert em.MID_CONVERSATION_OUTPUT_CONFIG_BETA in call["betas"]
    replayed = replay()[0]
    assert wire(_normalize_history_for_api(replayed)) == wire(
        _normalize_history_for_api(live_a + live_b)
    )
    # Turn B's first request carries turn A exactly as turn A sent it.
    assert wire(_without_cache_control(calls_b[0]["messages"][:len(live_a)])) == wire(
        _normalize_history_for_api(live_a)
    )


@pytest.mark.asyncio
async def test_marker_only_on_the_first_loop_call(monkeypatch, watchdog):
    enable(monkeypatch)
    history: list[dict] = []
    client, _ = _client(_end("a"), _end("b"))
    await em.with_live_marker(dict(LOW), _loop("one", history, client, watchdog))
    await _loop("resume", history, client, watchdog, prior=0)
    assert [m["role"] for m in history] == [
        "user", "system", "assistant", "user", "assistant",
    ]


@pytest.mark.asyncio
async def test_nested_loop_does_not_inherit_the_marker(monkeypatch, watchdog):
    enable(monkeypatch)
    sub_history: list[dict] = []
    sub_client, _ = _client(_end("sub"))

    async def run_tool(_name, _input):
        await _loop("sub", sub_history, sub_client, watchdog)
        return "ok"

    history: list[dict] = []
    client, _ = _client(_tool_use("tn"), _end("done"))
    await em.with_live_marker(
        dict(LOW), _loop("main", history, client, watchdog, execute_tool=run_tool),
    )
    assert history[1] == LOW
    assert [m["role"] for m in sub_history] == ["user", "assistant"]
    assert em.live_effort_marker.get() is None


# --- 400 fail-safe -----------------------------------------------------------


def _bad_request(message: str) -> anthropic.BadRequestError:
    request = httpx.Request("POST", "http://test.invalid/v1/messages")
    return anthropic.BadRequestError(
        message, response=httpx.Response(400, request=request), body=None,
    )


@pytest.mark.parametrize("message", [
    "messages.3.output_config: Extra inputs are not permitted",
    "output_config.effort requires a model that supports per-turn effort",
    "per-message output_config.effort requires thinking to be enabled",
])
@pytest.mark.asyncio
async def test_rejection_disables_strips_and_retries_once(
    monkeypatch, watchdog, caplog, message,
):
    enable(monkeypatch)
    history = [{"role": "user", "content": "old"}, dict(LOW),
               {"role": "assistant", "content": "ok"}]
    client, calls = _client(_Stream(exc=_bad_request(message)), _end("fine"))
    with caplog.at_level(logging.WARNING):
        result = await em.with_live_marker(
            dict(MEDIUM), _loop("new", history, client, watchdog, prior=3),
        )
    assert result.text == "fine"
    assert em.has_effort_markers(calls[0]["messages"])
    assert not em.has_effort_markers(calls[1]["messages"])
    assert em.MID_CONVERSATION_OUTPUT_CONFIG_BETA not in calls[1]["betas"]
    assert em.effort_markers_enabled() is False
    assert sum("disabled for this process" in r.getMessage() for r in caplog.records) == 1
    assert not em.disable_effort_markers("again")  # logs once per process
    # Stored levels are ignored for the rest of the process.
    persist("one", effort="low")
    assert not em.has_effort_markers(replay()[0])


@pytest.mark.asyncio
async def test_second_rejection_is_not_retried(monkeypatch, watchdog):
    enable(monkeypatch)
    error = "messages.1.output_config: Extra inputs are not permitted"
    client, _ = _client(
        _Stream(exc=_bad_request(error)), _Stream(exc=_bad_request(error)),
    )
    with pytest.raises(anthropic.BadRequestError):
        await em.with_live_marker(
            dict(LOW), _loop("new", [], client, watchdog),
        )


@pytest.mark.asyncio
async def test_unrelated_400_or_markerless_request_is_raised(monkeypatch, watchdog):
    enable(monkeypatch)
    client, _ = _client(_Stream(exc=_bad_request("prompt is too long")))
    with pytest.raises(anthropic.BadRequestError):
        await em.with_live_marker(dict(LOW), _loop("new", [], client, watchdog))
    assert em.effort_markers_enabled() is True
    error = "messages.1.output_config: Extra inputs are not permitted"
    client, _ = _client(_Stream(exc=_bad_request(error)))
    with pytest.raises(anthropic.BadRequestError):
        await _loop("plain", [], client, watchdog)
    assert em.effort_markers_enabled() is True


# --- side question -----------------------------------------------------------


@pytest.mark.asyncio
async def test_side_question_restores_its_own_effort(monkeypatch):
    from services.claude_api import side_question as sq

    enable(monkeypatch)
    prior = [{"role": "user", "content": "a"}, dict(LOW),
             {"role": "assistant", "content": "b"}]
    monkeypatch.setattr(
        sq, "load_api_replay_channel",
        lambda _ch: session.ReplayLoad(prior, "", "", effort_current="low"),
    )
    client, calls = _client(_end("answer"))
    monkeypatch.setattr(sq, "CLAUDE_MODEL", SUPPORTED)
    await sq.answer_side_question(CHANNEL, "q", client)
    sent = calls[0]["messages"]
    assert sent[3]["role"] == "user" and sent[4] == MEDIUM
