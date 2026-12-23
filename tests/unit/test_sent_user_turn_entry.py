"""ADR-0078 through the provider's own persist path (entry.call_with_tools).

The turn runs the real replay load, run_agent_loop and JSONL write against a
scripted client (tests/_entry_turn_harness.py), so the stored row and the
next request are what the bot would produce.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from services import session
from services.claude_api import entry
from tests import _entry_turn_harness as h

CHANNEL = 100000000000191
RECALL = "<retrieved_memories>\nalice likes tea\n</retrieved_memories>"
CACHE = {"type": "ephemeral", "ttl": "1h"}


@pytest.fixture(autouse=True)
def _env(tmp_state_dir, monkeypatch):
    for name in (
        "HISTORY_PERSIST_SENT_USER_TURN",
        "HISTORY_REPLAY_SENT_USER_TURN",
        "COMPACT_HISTORY_SENT_USER_CHARS",
        "CLAUDE_API_REPLAY_EXTRA_ROWS",
        "MICROCOMPACT_STICKY",
    ):
        monkeypatch.delenv(name, raising=False)
    h.install(monkeypatch)
    monkeypatch.setattr(entry, "execute_builtin_tool", AsyncMock(return_value="BODY"))


def stored_rows() -> list[dict]:
    volatile = {"timestamp", "source_id"}
    with open(session._history_file(CHANNEL), encoding="utf-8") as f:
        return [
            {k: v for k, v in json.loads(line).items() if k not in volatile}
            for line in f
        ]


async def two_turns(monkeypatch):
    _, first = await h.run_turn(
        monkeypatch, f"{RECALL}\n\nhello there", CHANNEL, h.end_turn("hi back"),
        raw_user_text="hello there",
    )
    _, second = await h.run_turn(
        monkeypatch, "second", CHANNEL, h.tool_turn("toolu_1"), h.end_turn("done"),
    )
    return first, second


def text_of(message: dict) -> str:
    content = message["content"]
    if isinstance(content, str):
        return content
    return "".join(b.get("text", "") for b in content if b.get("type") == "text")


def recall_count(request: dict) -> int:
    return sum(text_of(m).count("alice likes tea") for m in request["messages"])


# Today's rows and requests, pinned: the flag-off path must not move a byte.
BASE_ROWS = [
    {
        "role": "user", "content": "hello there", "author": "alice",
        "author_id": "111", "context_snapshot": RECALL, "channel_id": CHANNEL,
    },
    {
        "role": "assistant", "content": "hi back",
        "api_messages": [{"role": "assistant", "content": [{"type": "text", "text": "hi back"}]}],
        "channel_id": CHANNEL,
    },
    {
        "role": "user", "content": "second", "author": "alice",
        "author_id": "111", "context_snapshot": RECALL, "channel_id": CHANNEL,
    },
    {
        "role": "assistant", "content": "done",
        "api_messages": [
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "toolu_1", "name": "Read",
                 "input": {"file_path": "a"}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_1", "content": "BODY"},
            ]},
            {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
        ],
        "channel_id": CHANNEL,
    },
]
BASE_SECOND_REQUEST = [
    {"role": "user", "content": [
        {"type": "text", "text": "[発言者: alice]\nhello there", "cache_control": CACHE},
    ]},
    {"role": "assistant", "content": [{"type": "text", "text": "hi back"}]},
    {"role": "user", "content": [
        {"type": "text", "text": f"{RECALL}\n\nsecond", "cache_control": CACHE},
    ]},
]


@pytest.mark.asyncio
async def test_flag_off_turns_persist_and_replay_as_before(monkeypatch):
    first, second = await two_turns(monkeypatch)
    assert first[0]["messages"] == [{"role": "user", "content": [
        {"type": "text", "text": f"{RECALL}\n\nhello there", "cache_control": CACHE},
    ]}]
    assert second[0]["messages"] == BASE_SECOND_REQUEST
    assert stored_rows() == BASE_ROWS
    replay = session.load_api_replay_channel(CHANNEL)
    assert replay[0][0] == {"role": "user", "content": "[発言者: alice]\nhello there"}
    assert replay[0][2] == {"role": "user", "content": "[発言者: alice]\nsecond"}
    assert replay.sent_user_texts == ()


@pytest.mark.asyncio
async def test_flag_on_stores_the_first_request_user_turn(monkeypatch):
    monkeypatch.setenv("HISTORY_PERSIST_SENT_USER_TURN", "1")
    first, second = await two_turns(monkeypatch)
    sent = first[0]["messages"][-1]["content"][0]["text"]
    rows = stored_rows()
    assert rows[0]["sent_content"] == sent
    assert rows[2]["sent_content"] == "second"
    # The next request opens with exactly the bytes the first one sent.
    assert second[0]["messages"][0] == first[0]["messages"][0]
    # Apart from sent_content the rows are today's rows.
    assert [
        {k: v for k, v in row.items() if k != "sent_content"} for row in rows
    ] == BASE_ROWS


@pytest.mark.asyncio
async def test_restricted_turn_stores_no_sent_content(monkeypatch):
    monkeypatch.setenv("HISTORY_PERSIST_SENT_USER_TURN", "1")
    await h.run_turn(
        monkeypatch, "outside question", CHANNEL, h.end_turn("answer"),
        restricted=True,
    )
    rows = stored_rows()
    assert rows and all("sent_content" not in row for row in rows)


@pytest.mark.asyncio
async def test_snapshot_rides_in_the_replayed_turn_not_twice(monkeypatch):
    monkeypatch.setenv("HISTORY_PERSIST_SENT_USER_TURN", "1")
    _first, second = await two_turns(monkeypatch)
    assert recall_count(second[0]) == 1
    assert "alice likes tea" in text_of(second[0]["messages"][0])
    assert text_of(second[0]["messages"][2]) == "second"
    # Still once a turn later (the skip does not alternate).
    _, third = await h.run_turn(monkeypatch, "third", CHANNEL, h.end_turn("ok"))
    assert recall_count(third[0]) == 1
    assert text_of(third[0]["messages"][-1]) == "third"


@pytest.mark.asyncio
async def test_snapshot_is_reinjected_when_stored_turns_are_not_replayed(monkeypatch):
    monkeypatch.setenv("HISTORY_PERSIST_SENT_USER_TURN", "1")
    await h.run_turn(
        monkeypatch, f"{RECALL}\n\nhello there", CHANNEL, h.end_turn("hi back"),
        raw_user_text="hello there",
    )
    monkeypatch.setenv("HISTORY_REPLAY_SENT_USER_TURN", "0")
    _, second = await h.run_turn(monkeypatch, "second", CHANNEL, h.end_turn("ok"))
    # Compact replay again: the snapshot goes back in front of the new turn.
    assert second[0]["messages"][0]["content"][0]["text"] == "[発言者: alice]\nhello there"
    assert recall_count(second[0]) == 1
    assert text_of(second[0]["messages"][-1]) == f"{RECALL}\n\nsecond"


@pytest.mark.asyncio
async def test_each_speaker_replays_only_their_own_sent_turns(monkeypatch):
    monkeypatch.setenv("HISTORY_PERSIST_SENT_USER_TURN", "1")
    _, alice_first = await h.run_turn(
        monkeypatch, f"{RECALL}\n\nhello there", CHANNEL, h.end_turn("hi back"),
        raw_user_text="hello there",
    )
    _, bob = await h.run_turn(
        monkeypatch, "bob here", CHANNEL, h.end_turn("hi bob"),
        author="bob", user_id=222,
    )
    # Bob's request carries Alice's turn in the compact form, not her bytes.
    assert text_of(bob[0]["messages"][0]) == "[発言者: alice]\nhello there"
    rows = stored_rows()
    assert rows[0]["sent_content"] == f"{RECALL}\n\nhello there"
    # (The latest recall snapshot still rides into Bob's turn as it does
    # today; it is stored inside his own row and replays only to him.)
    assert rows[2]["sent_content"].endswith("bob here") and rows[2]["author_id"] == "222"
    _, alice_again = await h.run_turn(monkeypatch, "me again", CHANNEL, h.end_turn("ok"))
    # Alice gets her own turn back verbatim and Bob's in the compact form.
    assert text_of(alice_again[0]["messages"][0]) == text_of(
        alice_first[0]["messages"][0]
    ) == f"{RECALL}\n\nhello there"
    assert text_of(alice_again[0]["messages"][2]) == "[発言者: bob]\nbob here"


@pytest.mark.asyncio
async def test_recovery_and_sleep_directive_turns_store_no_sent_content(monkeypatch):
    monkeypatch.setenv("HISTORY_PERSIST_SENT_USER_TURN", "1")
    monkeypatch.setattr(entry, "pop_pending_recovery", lambda _ch: True)
    _, first = await h.run_turn(monkeypatch, "after compaction", CHANNEL, h.end_turn("ok"))
    assert "Post-compaction recovery" in text_of(first[0]["messages"][-1])
    monkeypatch.setattr(entry, "pop_pending_recovery", lambda _ch: False)
    sleep = (
        '<sleep_enforcement priority="highest" note="n">\nlate\n</sleep_enforcement>'
        "\n\nstill up"
    )
    await h.run_turn(
        monkeypatch, sleep, CHANNEL, h.end_turn("go to bed"), raw_user_text="still up",
    )
    _, third = await h.run_turn(monkeypatch, "morning", CHANNEL, h.end_turn("hi"))
    rows = stored_rows()
    assert "sent_content" not in rows[0] and "sent_content" not in rows[2]
    assert rows[4]["sent_content"] == "morning"
    # Replayed later, neither directive comes back.
    replayed = " ".join(text_of(m) for m in third[0]["messages"])
    assert "Post-compaction recovery" not in replayed
    assert "sleep_enforcement" not in replayed
