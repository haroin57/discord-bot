"""Shared mem0 MCP behaviour carried over from the pre-#130 overlay (ADR-0065).

The :8013 daemon ran an out-of-repo overlay of ``mcp_mem0_server.py`` until the
release migration. These tests pin the behaviour that overlay provided and the
kanae-prod server lacked: retrieval v1 on the plain path, the "関連: " marker
for associates, and the memory-ledger filter.
"""

from unittest.mock import AsyncMock

import pytest

import mcp_mem0_server as _m

UID = _m.DEFAULT_USER_ID


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setattr("config.STATE_DIR", str(tmp_path))
    for name in ("search_memories", "search_memories_smart", "get_all_memories"):
        monkeypatch.setattr(_m, name, AsyncMock(return_value=[]))
    yield


@pytest.mark.asyncio
async def test_plain_search_routes_to_v1_when_enabled(monkeypatch):
    monkeypatch.setattr(_m, "_retrieval_v1_enabled", lambda: True)
    _m.search_memories_smart.return_value = [{"id": "a", "memory": "fact", "user_id": UID}]

    out = await _m.search(query="q", limit=3, user_id=UID)

    _m.search_memories_smart.assert_awaited_once_with(
        query="q", user_id=UID, limit=3, rewrite=False, rerank=False, include_core=False,
    )
    _m.search_memories.assert_not_awaited()
    assert "fact" in out


@pytest.mark.asyncio
async def test_plain_search_stays_legacy_when_v1_disabled(monkeypatch):
    monkeypatch.setattr(_m, "_retrieval_v1_enabled", lambda: False)
    _m.search_memories.return_value = [{"id": "a", "memory": "fact", "user_id": UID}]

    await _m.search(query="q", user_id=UID)

    _m.search_memories.assert_awaited_once()
    _m.search_memories_smart.assert_not_awaited()


def test_v1_probe_follows_retrieval_mode(monkeypatch):
    monkeypatch.setenv("MEM0_RETRIEVAL_MODE", "v1")
    assert _m._retrieval_v1_enabled() is True
    monkeypatch.setenv("MEM0_RETRIEVAL_MODE", "legacy")
    assert _m._retrieval_v1_enabled() is False


def test_associates_are_marked():
    out = _m._format_for_mcp([
        {"memory": "direct"},
        {"memory": "linked", "_assoc": True},
    ])
    assert "- direct" in out
    assert "- 関連: linked" in out


@pytest.mark.asyncio
async def test_private_scope_rows_are_not_returned():
    _m.search_memories.return_value = [
        {"id": "p", "memory": "secret", "user_id": UID, "metadata": {"scope": "private"}},
        {"id": "s", "memory": "shared fact", "user_id": UID, "metadata": {}},
    ]

    out = await _m.search(query="q", user_id=UID)

    assert "shared fact" in out
    assert "secret" not in out


@pytest.mark.asyncio
async def test_list_all_applies_the_ledger_filter():
    _m.get_all_memories.return_value = [
        {"id": "p", "memory": "secret", "user_id": UID, "metadata": {"scope": "case", "case_id": "x"}},
        {"id": "s", "memory": "shared fact", "user_id": UID, "metadata": {}},
    ]

    out = await _m.list_all(user_id=UID)

    assert "shared fact" in out
    assert "secret" not in out


@pytest.mark.asyncio
async def test_policy_failure_returns_no_unfiltered_rows(monkeypatch):
    _m.search_memories.return_value = [{"id": "s", "memory": "shared fact", "user_id": UID}]

    def broken():
        raise RuntimeError("ledger unavailable")

    monkeypatch.setattr(_m, "get_memory_policy", broken)

    out = await _m.search(query="q", user_id=UID)

    assert "memory policy unavailable" in out
    assert "shared fact" not in out


@pytest.mark.asyncio
async def test_list_all_pages_do_not_repeat_ledger_records(monkeypatch):
    calls = []

    class _Policy:
        def filter_memories(self, rows, owner, is_private=False):
            return rows

        def _all(self):
            return []

        def recall(self, owner, is_private=False, query=""):
            calls.append(owner)
            return [{"id": "ledger-1", "memory": "explicit fact", "user_id": owner}]

    monkeypatch.setattr(_m, "get_memory_policy", _Policy)
    _m.get_all_memories.return_value = [
        {"id": f"m{i}", "memory": f"fact {i}", "user_id": UID} for i in range(4)
    ]

    first = await _m.list_all(user_id=UID, limit=10, offset=0)
    second = await _m.list_all(user_id=UID, limit=2, offset=2)

    assert "explicit fact" in first
    assert "explicit fact" not in second
    assert calls == [UID]
