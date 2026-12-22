"""Context-size knobs: decoupled in-loop threshold and re-anchor microcompact (ADR-0078, B6)."""

from __future__ import annotations

import functools

import pytest

import config
from services import session
from services.claude_api import compaction
from services.claude_api import microcompact as mc
from services.claude_api.compaction import (
    compact_threshold_tokens,
    proactive_hard_threshold_tokens,
)
from services.stable_replay import StableReplayWindow

CHANNEL = 100000000000179


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for name in (
        "PROACTIVE_COMPACT_HARD_PCT",
        "MICROCOMPACT_ON_REANCHOR",
        "CLAUDE_API_REPLAY_EXTRA_ROWS",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config, "CONTEXT_1M_ENABLED", True)
    monkeypatch.setattr(config, "CLAUDE_MAX_TOKENS", 64000)
    monkeypatch.setattr(config, "HISTORY_COMPACT_PCT_OVERRIDE", 0)
    monkeypatch.setattr(mc, "_sticky", type(mc._sticky)())
    monkeypatch.setattr(compaction, "_hard_pct_warned", set())


# --- in-loop threshold -------------------------------------------------------
def test_default_in_loop_threshold_is_unchanged(monkeypatch):
    assert proactive_hard_threshold_tokens() == compact_threshold_tokens() == 967_000
    monkeypatch.setattr(config, "HISTORY_COMPACT_PCT_OVERRIDE", 10)
    # Without the env var the in-loop fold still follows the boundary dial.
    assert proactive_hard_threshold_tokens() == compact_threshold_tokens() == 100_000


def test_explicit_hard_pct_decouples_in_loop_from_boundary(monkeypatch):
    monkeypatch.setattr(config, "HISTORY_COMPACT_PCT_OVERRIDE", 10)
    monkeypatch.setenv("PROACTIVE_COMPACT_HARD_PCT", "97")
    assert compact_threshold_tokens() == 100_000
    assert proactive_hard_threshold_tokens() == 970_000
    monkeypatch.setattr(config, "CONTEXT_1M_ENABLED", False)
    assert proactive_hard_threshold_tokens() == 194_000


@pytest.mark.parametrize(
    "raw",
    ["", "0", "-5", "abc", "inf", "-inf", "nan", "1e999", "100.5", "150"],
)
def test_unusable_hard_pct_falls_back_to_delegation(monkeypatch, raw):
    monkeypatch.setattr(config, "HISTORY_COMPACT_PCT_OVERRIDE", 10)
    monkeypatch.setenv("PROACTIVE_COMPACT_HARD_PCT", raw)
    assert proactive_hard_threshold_tokens() == 100_000


def test_full_window_hard_pct_is_honoured(monkeypatch):
    monkeypatch.setenv("PROACTIVE_COMPACT_HARD_PCT", "100")
    assert proactive_hard_threshold_tokens() == 1_000_000


def test_hard_pct_below_boundary_warns_once_and_is_honoured(monkeypatch, caplog):
    monkeypatch.setenv("PROACTIVE_COMPACT_HARD_PCT", "50")
    with caplog.at_level("WARNING", logger=compaction.__name__):
        assert proactive_hard_threshold_tokens() == 500_000
        assert proactive_hard_threshold_tokens() == 500_000
    warnings = [r for r in caplog.records if "PROACTIVE_COMPACT_HARD_PCT" in r.message]
    assert len(warnings) == 1
    assert "below boundary compaction (967000)" in warnings[0].getMessage()


def test_hard_pct_above_boundary_does_not_warn(monkeypatch, caplog):
    monkeypatch.setattr(config, "HISTORY_COMPACT_PCT_OVERRIDE", 10)
    monkeypatch.setenv("PROACTIVE_COMPACT_HARD_PCT", "97")
    with caplog.at_level("WARNING", logger=compaction.__name__):
        assert proactive_hard_threshold_tokens() == 970_000
    assert not [r for r in caplog.records if "PROACTIVE_COMPACT_HARD_PCT" in r.message]


# --- re-anchor detection ------------------------------------------------------
def rows(count: int) -> list[dict]:
    return [
        {"role": "user" if index % 2 == 0 else "assistant", "content": f"m{index}"}
        for index in range(count)
    ]


@pytest.fixture
def stable_loader(monkeypatch):
    source = rows(4)

    def tail(path, maximum, **kwargs):
        return [dict(row) for row in source[-maximum:]]

    monkeypatch.setattr(session, "MAX_MESSAGES_PER_CHANNEL", 2)
    monkeypatch.setattr(session, "_tail_jsonl", tail)
    monkeypatch.setattr(session, "_stable_api_replay_window", StableReplayWindow())
    return source


def test_reanchor_true_on_first_sight_and_anchor_change_false_when_warm(
    stable_loader, monkeypatch,
):
    monkeypatch.setenv("CLAUDE_API_REPLAY_EXTRA_ROWS", "2")
    first = session.load_api_replay_channel(CHANNEL)
    assert first.reanchored is True
    assert len(first) == 3  # still a 3-tuple for every caller
    stable_loader.extend(rows(6)[4:])  # one more pair: fits the extra budget
    warm = session.load_api_replay_channel(CHANNEL)
    assert warm.reanchored is False
    assert warm[0][: len(first[0])] == first[0]
    stable_loader.extend(rows(8)[6:])  # budget exhausted: window rotates
    rotated = session.load_api_replay_channel(CHANNEL)
    assert rotated.reanchored is True


def test_no_stable_window_means_no_reanchor(stable_loader):
    assert session.load_api_replay_channel(CHANNEL).reanchored is False


# --- reanchor_microcompact ----------------------------------------------------
def tool_pair(tid: str, name: str) -> list[dict]:
    return [
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": tid, "name": name, "input": {}},
        ]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tid, "content": f"BODY-{tid}-" + "x" * 400},
        ]},
    ]


def transcript() -> list[dict]:
    messages = [{"role": "user", "content": "start"}]
    for index in range(6):
        messages += tool_pair(f"b{index}", "Bash")
    messages += tool_pair("m0", "mcp__mem0__search")
    return messages


def results(messages: list[dict]) -> dict:
    return {
        block["tool_use_id"]: block["content"]
        for message in messages if isinstance(message["content"], list)
        for block in message["content"] if block.get("type") == "tool_result"
    }


def test_reanchor_microcompact_only_clears_old_compactable_results():
    messages = transcript()
    out, saved = mc.reanchor_microcompact(
        CHANNEL, messages, gap_minutes=0.0, gap_threshold_min=60.0, keep_recent=2,
    )
    cleared = {tid for tid, body in results(out).items() if body == mc.PLACEHOLDER}
    assert cleared == {"b0", "b1", "b2", "b3"}
    assert results(out)["m0"].startswith("BODY-m0")
    assert saved > 0
    assert results(messages)["b0"].startswith("BODY-b0")  # input not mutated


def test_reanchor_decision_is_repeated_by_sticky_warm_turns():
    messages = transcript()
    out, _ = mc.reanchor_microcompact(CHANNEL, messages, keep_recent=2)
    later = messages + tool_pair("b9", "Bash")
    warm, _ = mc.sticky_microcompact(
        CHANNEL, later, gap_minutes=0.0, gap_threshold_min=60.0, keep_recent=2,
    )
    assert warm[: len(out)] == out
    assert results(warm)["b9"].startswith("BODY-b9")


def test_select_microcompact_flag_gating(monkeypatch):
    def target(selected):
        return selected.func if isinstance(selected, functools.partial) else selected

    assert target(mc.select_microcompact(CHANNEL, sticky=True, reanchored=True)) is mc.sticky_microcompact
    monkeypatch.setenv("MICROCOMPACT_ON_REANCHOR", "1")
    assert target(mc.select_microcompact(CHANNEL, sticky=True, reanchored=True)) is mc.reanchor_microcompact
    assert target(mc.select_microcompact(CHANNEL, sticky=True, reanchored=False)) is mc.sticky_microcompact
    # Requires the sticky state; without it the plain gap rule stays.
    assert mc.select_microcompact(CHANNEL, sticky=False, reanchored=True) is mc.microcompact_tool_results
