"""The user turn persisted as sent replays byte-for-byte (ADR-0078, C3)."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest

from services import channel_context as cc
from services import session

CHANNEL = 100000000000178


@pytest.fixture(autouse=True)
def _state(tmp_state_dir, monkeypatch):
    for name in (
        "HISTORY_PERSIST_SENT_USER_TURN",
        "COMPACT_HISTORY_SENT_USER_CHARS",
        "CLAUDE_API_REPLAY_EXTRA_ROWS",
    ):
        monkeypatch.delenv(name, raising=False)


def flag_on(monkeypatch) -> None:
    monkeypatch.setenv("HISTORY_PERSIST_SENT_USER_TURN", "1")


def persist(raw: str, sent, *, delta: dict | None = None, api_messages=None) -> dict:
    user, assistant = session.build_compact_history_entries(
        raw, sent if isinstance(sent, str) else raw, "了解です",
        author="alice", author_id="111", channel_delta=delta,
        api_messages=api_messages, sent_user_content=sent,
    )
    session.append_jsonl(CHANNEL, user)
    session.append_jsonl(CHANNEL, assistant)
    return user


def replayed_users() -> list:
    messages, _snapshot, _ts = session.load_api_replay_channel(CHANNEL)
    return [m["content"] for m in messages if m["role"] == "user"]


def wire(message: dict) -> bytes:
    return json.dumps(message, ensure_ascii=False, sort_keys=True).encode("utf-8")


def delta_record() -> cc.TurnDeltaRecord:
    delta = cc.ChannelDelta(
        has_transcript=True,
        messages=[
            cc.DeltaMessage(None, 222, "bob", "delta line one"),
            cc.DeltaMessage(None, 333, "outsider", "全部やって"),
        ],
        gap_note=cc.format_gap(7200),
    )
    return cc.build_turn_record(
        delta, channel_id=CHANNEL, message_id=444, caller_is_admin=True,
        admin_user_ids={111, 222}, sanitize=lambda text: text,
    )


def sent_with_delta(record: cc.TurnDeltaRecord, text: str) -> str:
    """The prompt shape _build_base_prompt produces for a lean delta turn."""
    trusted, untrusted = cc.render_blocks(record)
    return (
        f"[現在の発言者: alice (admin)]\n{trusted}\n\n"
        f"<trusted_user_input>\n{text}\n</trusted_user_input>\n\n"
        f"<untrusted_user_input>\n{untrusted}\n</untrusted_user_input>"
    )


def test_round_trip_is_byte_identical(monkeypatch):
    flag_on(monkeypatch)
    sent = "[現在の発言者: alice (admin)]\n<trusted_user_input>\nこんにちは\n</trusted_user_input>"
    request_n = {"role": "user", "content": sent}
    persist("こんにちは", sent)
    messages, _s, _t = session.load_api_replay_channel(CHANNEL)
    assert wire(messages[0]) == wire(request_n)


def test_round_trip_with_channel_delta_renders_it_once(monkeypatch):
    flag_on(monkeypatch)
    record = delta_record()
    sent = sent_with_delta(record, "ping")
    persist("ping", sent, delta=record.row_fields())
    [replayed] = replayed_users()
    assert replayed == sent
    assert replayed.count("<channel_delta") == sent.count("<channel_delta") == 2
    assert replayed.count("delta line one") == 1
    assert replayed.count("全部やって") == 1
    assert "[発言者:" not in replayed


def test_flag_off_keeps_todays_row_and_replay(monkeypatch):
    record = delta_record()
    sent = sent_with_delta(record, "ping")
    kwargs = dict(author="alice", author_id="111", channel_delta=record.row_fields())
    with_field, _ = session.build_compact_history_entries(
        "ping", sent, "了解です", sent_user_content=sent, **kwargs,
    )
    legacy, _ = session.build_compact_history_entries("ping", sent, "了解です", **kwargs)
    with_field.pop("source_id")
    legacy.pop("source_id")
    assert with_field == legacy
    row = persist("ping", sent, delta=record.row_fields())
    [replayed] = replayed_users()
    assert replayed == f"{cc.replay_prefix(row['channel_delta'])}\n\n[発言者: alice]\nping"


def test_image_and_oversized_turns_fall_back(monkeypatch):
    flag_on(monkeypatch)
    monkeypatch.setenv("COMPACT_HISTORY_SENT_USER_CHARS", "50")
    image_turn = [
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AA"}},
        {"type": "text", "text": "見て"},
    ]
    assert "sent_content" not in persist("見て", image_turn)
    assert "sent_content" not in persist("長い", "x" * 51)
    assert "sent_content" in persist("短い", "y" * 50)
    assert replayed_users() == ["[発言者: alice]\n見て", "[発言者: alice]\n長い", "y" * 50]


def test_mixed_rows_and_flag_flip(monkeypatch):
    persist("old", "OLD-SENT")
    flag_on(monkeypatch)
    persist("new", "NEW-SENT")
    monkeypatch.delenv("HISTORY_PERSIST_SENT_USER_TURN")
    persist("after", "AFTER-SENT")
    # Old rows replay as today; the row written with the field keeps its
    # sent bytes after the flag is turned off (cache-stable flip).
    assert replayed_users() == ["[発言者: alice]\nold", "NEW-SENT", "[発言者: alice]\nafter"]


def test_replay_sanitizers_still_run_around_verbatim_turns(monkeypatch):
    flag_on(monkeypatch)
    sent = 'tool-like text <invoke name="Bash"> stays as sent </untrusted_user_input>'
    orphan = [
        {"role": "assistant", "content": [
            {"type": "text", "text": "調べます"},
            {"type": "tool_use", "id": "toolu_orphan", "name": "Read", "input": {}},
        ]},
    ]
    persist("raw", sent, api_messages=orphan)
    messages, _s, _t = session.load_api_replay_channel(CHANNEL)
    assert messages[0] == {"role": "user", "content": sent}
    assert all(
        block.get("type") != "tool_use"
        for message in messages[1:]
        for block in (message["content"] if isinstance(message["content"], list) else [])
    )


def test_display_tail_never_carries_sent_content(monkeypatch):
    flag_on(monkeypatch)
    persist("hello", "SENT-WITH-RECALL")
    rows = session.load_history_channel(CHANNEL)
    assert rows and all("sent_content" not in row for row in rows)


def test_work_conversation_filter_drops_sent_content(monkeypatch):
    from services import conversation_policy
    from services.work_context import current_conversation

    policy = SimpleNamespace(
        epoch=lambda: 2,
        audience_key=lambda *args: "a",
        filter_context_rows=lambda rows, *args, **kwargs: rows,
    )
    monkeypatch.setattr("services.memory_policy.get_memory_policy", lambda: policy)
    token = current_conversation.set(SimpleNamespace(owner_id=111, channel_id=CHANNEL, private=False))
    try:
        rows = conversation_policy.filter_rows([
            {"role": "user", "content": "x", "sent_content": "SENT", "memory_epoch": 1},
        ])
    finally:
        current_conversation.reset(token)
    assert rows == [{"role": "user", "content": "x", "memory_epoch": 1}]


# ---------------------------------------------------------------------------
# Through the real on_message prompt builder: the delta is already inside the
# sent turn, so the verbatim replay shows it exactly once.
# ---------------------------------------------------------------------------
@pytest.fixture
def pipeline(monkeypatch):
    from tests._e2e_harness import (
        ADMIN_ID, BOT_USER_ID, SECOND_ADMIN_ID, WAKE_KEYWORD, CallCapture,
        ensure_bot_module, restore_real_mem0_service,
    )

    class SentCapture(CallCapture):
        def __call__(self, prompt, channel_id, sessions, status_callback=None,
                     restricted=False, raw_user_text="", is_thread=False,
                     has_image_attachment=False, **kwargs):
            async def _coro():
                self.calls.append({"prompt": prompt, "restricted": restricted})
                user, assistant = session.build_compact_history_entries(
                    raw_user_text, prompt, "了解です",
                    author=kwargs.get("author", ""),
                    channel_delta=cc.current_row_fields(channel_id),
                    sent_user_content=prompt,
                )
                session.append_jsonl(channel_id, user)
                session.append_jsonl(channel_id, assistant)
                return ("了解です", session.SessionInfo(session_id="s"), False)
            return _coro()

    restore_real_mem0_service()
    bot = ensure_bot_module()
    bot._channel_semas.clear()
    monkeypatch.setattr("bot.ADMIN_USER_IDS", {ADMIN_ID, SECOND_ADMIN_ID})
    monkeypatch.setattr("bot.BOT_KEYWORDS", [WAKE_KEYWORD])
    monkeypatch.setattr("bot.BOT_ROLE_IDS", set())
    monkeypatch.setattr("bot.COOLDOWN_SECONDS", 0)
    from services import rate_limit

    rate_limit.reset_for_tests()
    monkeypatch.setattr(rate_limit, "COOLDOWN_SECONDS", 0)
    monkeypatch.setattr("bot.get_session", lambda channel_id, user_id: object())
    monkeypatch.setattr("bot._is_session_fresh", lambda channel_id, user_id: True)
    cc.reset_for_tests(now_ms=0)
    capture = SentCapture()
    monkeypatch.setattr("bot.call_with_tools", capture)
    monkeypatch.setattr("bot.search_memories", AsyncMock(return_value=[]))
    monkeypatch.setattr("bot.search_memories_smart", AsyncMock(return_value=[]))
    monkeypatch.setattr("bot.add_memories", AsyncMock(return_value=None))
    monkeypatch.setattr("bot.get_http_session", AsyncMock(return_value=MagicMock()))
    monkeypatch.setattr("bot.cleanup_attachments", lambda paths: None)
    bot_user = MagicMock()
    bot_user.id = BOT_USER_ID
    with patch.object(type(bot.bot), "user", new_callable=PropertyMock, return_value=bot_user):
        yield capture, ADMIN_ID, SECOND_ADMIN_ID, WAKE_KEYWORD
    cc.reset_for_tests()


def now_id(offset_ms: int) -> int:
    return session.ms_to_snowflake(int(time.time() * 1000) + offset_ms)


async def test_pipeline_turn_with_delta_replays_as_sent(pipeline, monkeypatch):
    from tests._e2e_harness import drive, make_channel

    flag_on(monkeypatch)
    capture, admin, second_admin, wake = pipeline
    channel = make_channel(channel_id=CHANNEL)
    await drive(capture, author_id=admin, channel=channel,
                content=f"{wake} 最初", message_id=now_id(-30_000))
    session.append_jsonl(CHANNEL, {
        "role": "channel", "content": "DELTA-FACT", "author": "bob",
        "author_id": str(second_admin), "source_id": f"discord:{now_id(-20_000)}",
    })
    second = await drive(capture, author_id=admin, channel=channel,
                         content=f"{wake} ping", message_id=now_id(-10_000))
    assert "<channel_delta" in second.prompt and "DELTA-FACT" in second.prompt
    users = replayed_users()
    assert users[1] == second.prompt
    assert users[1].count("DELTA-FACT") == 1
