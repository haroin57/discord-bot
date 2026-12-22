"""Replay-window coverage: no row leaves the window un-summarized (ADR-0070)."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import services.claude_api.compaction as comp
from services import session

CHANNEL = 100000000000152
DAY_MS = 86_400_000


def iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S%z")


def write(rows: list[dict]) -> None:
    with open(session._history_file(CHANNEL), "a", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def turns(count: int, *, age_days: float = 0.0, prefix: str = "t") -> list[dict]:
    now = int(time.time() * 1000) - int(age_days * DAY_MS)
    rows = []
    for index in range(count):
        stamp = iso(now + index * 1000)
        rows.append({"role": "user", "content": f"{prefix}{index}", "timestamp": stamp})
        rows.append({"role": "assistant", "content": f"r{index}", "timestamp": stamp})
    return rows


@pytest.fixture(autouse=True)
def _small_window(tmp_state_dir, monkeypatch):
    monkeypatch.setattr(session, "MAX_MESSAGES_PER_CHANNEL", 5)  # window = 10 rows
    monkeypatch.setattr("config.HISTORY_WINDOW_COMPACT_MARGIN_ROWS", 3)
    monkeypatch.setattr("config.HISTORY_MAX_AGE_DAYS", 15)
    monkeypatch.setattr("config.HISTORY_WINDOW_COMPACT_MARGIN_DAYS", 2)
    comp._compact_failures.clear()
    comp._compact_blocked_until.clear()


def coverage():
    loaded = session.load_api_replay_channel(CHANNEL)
    messages, _snapshot, _ts = loaded  # still a 3-tuple for every caller
    return loaded.coverage


def test_window_with_room_needs_nothing():
    write(turns(3))
    assert coverage().compaction_plan() is None


def test_nearly_full_window_without_summary_triggers():
    write(turns(4))
    assert coverage().slack_rows == 2
    plan = coverage().compaction_plan()
    assert plan == {"reason": "rows"}


def test_recent_summary_covers_the_window():
    write(turns(4))
    write([{"role": "user", "content": "summary", "is_compact_summary": True,
            "keep_tail_rows": 2, "timestamp": iso(int(time.time() * 1000))}])
    write(turns(1, prefix="after"))
    cov = coverage()
    assert cov.uncovered_rows == 4 and cov.slack_rows >= 3
    assert cov.compaction_plan() is None


def test_rows_about_to_age_out_trigger_with_floor():
    write(turns(1, age_days=14, prefix="old"))
    write(turns(1, prefix="new"))
    plan = coverage().compaction_plan()
    assert plan["reason"] == "age" and plan["include_aged"] is True
    assert plan["cover_before_ms"] < int(time.time() * 1000) - 12 * DAY_MS


def test_rows_already_aged_out_without_summary_trigger():
    write(turns(1, age_days=20, prefix="gone"))
    write(turns(1, prefix="new"))
    cov = coverage()
    assert cov.aged_out == 2
    assert cov.compaction_plan()["include_aged"] is True


def _client(text: str):
    resp = SimpleNamespace(content=[SimpleNamespace(type="text", text=text)])
    create = AsyncMock(return_value=resp)
    return SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=create)))


async def test_age_compaction_folds_aged_rows_and_keeps_only_fresh_tail(monkeypatch):
    write(turns(2, age_days=20, prefix="gone"))
    write(turns(2, age_days=14, prefix="old"))
    write(turns(1, prefix="new"))
    plan = coverage().compaction_plan()
    assert plan is not None
    monkeypatch.setattr(comp, "HISTORY_COMPACT_ENABLED", True)
    client = _client("<summary>要約</summary>")
    result = await comp.compact_channel_history(
        CHANNEL, client, None, force=True, **plan,
    )
    assert result is not None
    sent = client.beta.messages.create.call_args.kwargs["messages"][0]["content"]
    for text in ("gone0", "gone1", "old0", "old1"):
        assert text in sent
    assert "new0" not in sent
    messages, _s, _t = session.load_api_replay_channel(CHANNEL)
    assert "要約" in messages[0]["content"]
    assert [m["content"] for m in messages[1:]] == ["new0", "r0"]
    # Covered now: the next turn does not fire again.
    assert coverage().compaction_plan() is None


def test_start_background_compaction_forwards_coverage(monkeypatch):
    seen = {}

    async def fake_compact(channel_id, api_client, status, **kwargs):
        seen.update(kwargs)

    monkeypatch.setattr(comp, "compact_channel_history", fake_compact)

    async def run():
        assert comp.start_background_compaction(CHANNEL, object(), reason="rows")
        await comp._bg_tasks[CHANNEL]

    import asyncio

    asyncio.run(run())
    assert seen == {"force": True, "reason": "rows"}
