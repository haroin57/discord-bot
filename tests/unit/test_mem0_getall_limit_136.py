"""#136: listing must not inherit mem0ai's silent ``limit=100`` default, and the
MCP ``delete`` ownership check must not depend on how large a namespace is.

The store double mirrors the mem0ai 1.0.11 surface the bot touches:
``Memory.get_all(..., limit=100)`` truncates when ``limit`` is omitted,
and ``Memory.get`` raises ``IndexError`` for an absent id (``ChromaDB.get``
indexes an empty result). Imports stay inside fixtures so the module collects
under both ``MEM0_ALPHA_ENABLED`` settings.
"""

import importlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

OWNER = "573489206240870410"  # mcp_mem0_server.DEFAULT_USER_ID
OTHER = "111111111111111111"  # a second allow-listed namespace
SDK_DEFAULT_LIMIT = 100  # mem0ai 1.0.11 Memory.get_all(limit=100)


class _FakeMem0:
    def __init__(self):
        self.rows: dict[str, dict] = {}  # insertion order = SDK listing order
        self.get_all_calls: list[dict] = []
        self.get_error: Exception | None = None

    def add_row(self, memory_id: str, user_id: str) -> None:
        self.rows[memory_id] = {"data": f"fact {memory_id}", "user_id": user_id}

    def get_all(self, *, user_id=None, filters=None, limit=SDK_DEFAULT_LIMIT):
        self.get_all_calls.append({"user_id": user_id, "limit": limit})
        owned = [(i, p) for i, p in self.rows.items() if p["user_id"] == user_id]
        if limit is not None:
            owned = owned[:limit]
        return {"results": [
            {"id": i, "memory": p["data"], "user_id": p["user_id"]} for i, p in owned
        ]}

    def get(self, memory_id):
        if self.get_error is not None:
            raise self.get_error
        payload = self.rows.get(memory_id)
        if payload is None:
            raise IndexError("list index out of range")
        return {"id": memory_id, "memory": payload["data"], "user_id": payload["user_id"]}


@pytest.fixture(scope="module")
def mods():
    """Import once, ahead of the per-test process-state snapshot: with
    ``MEM0_ALPHA_ENABLED=1`` the bridge mirrors its settings into os.environ."""
    from services.mem0 import client

    return SimpleNamespace(
        client=client,
        # Where get_all_memories resolves ``_get_mem0``: services.mem0.client
        # (legacy) or llm_mem0.client behind the alpha facade.
        impl=importlib.import_module(client.get_all_memories.__module__),
        server=importlib.import_module("mcp_mem0_server"),
    )


def _route_store(monkeypatch, mods, fake) -> None:
    getter = Mock(return_value=fake)
    for module in {mods.client, mods.impl}:
        monkeypatch.setattr(module, "_get_mem0", getter)
        # Legacy-only OAuth hooks; the alpha facade has no-op equivalents.
        monkeypatch.setattr(module, "_refresh_token_if_available", AsyncMock(), raising=False)
        monkeypatch.setattr(module, "_refresh_mem0_client_token", Mock(), raising=False)


@pytest.fixture
def store(monkeypatch, mods):
    """Route every ``_get_mem0`` the listing/delete paths can reach to one fake."""
    fake = _FakeMem0()
    _route_store(monkeypatch, mods, fake)
    return fake


@pytest.fixture
def client(mods, store):
    return mods.client


@pytest.fixture
def mcp(monkeypatch, mods, store):
    server = mods.server
    monkeypatch.setattr(server, "_ALLOWED_USER_IDS", frozenset({OWNER, OTHER}))
    monkeypatch.setattr(server, "delete_memory", AsyncMock(return_value=True))
    return server


def _fill(store: _FakeMem0, user_id: str, count: int, prefix: str = "m") -> list[str]:
    ids = [f"{prefix}-{n:04d}" for n in range(count)]
    for memory_id in ids:
        store.add_row(memory_id, user_id)
    return ids


# ---------------------------------------------------------------------------
# get_all_memories
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kwargs", [{}, {"limit": None}], ids=["omitted", "explicit-none"])
async def test_get_all_memories_forwards_unbounded_limit(client, store, kwargs):
    _fill(store, OWNER, 150)
    rows = await client.get_all_memories(OWNER, **kwargs)

    assert store.get_all_calls == [{"user_id": OWNER, "limit": None}]
    assert len(rows) == 150


async def test_get_all_memories_forwards_explicit_limit(client, store):
    _fill(store, OWNER, 150)
    rows = await client.get_all_memories(OWNER, limit=7)

    assert store.get_all_calls == [{"user_id": OWNER, "limit": 7}]
    assert [r["id"] for r in rows] == [f"m-{n:04d}" for n in range(7)]


@pytest.mark.parametrize("limit", [0, -1, "5", 2.5])
async def test_get_all_memories_rejects_invalid_limit(client, store, limit):
    _fill(store, OWNER, 3)
    with pytest.raises(ValueError):
        await client.get_all_memories(OWNER, limit=limit, strict=True)
    assert await client.get_all_memories(OWNER, limit=limit) == []
    assert store.get_all_calls == []


# ---------------------------------------------------------------------------
# MCP delete ownership
# ---------------------------------------------------------------------------


async def test_delete_succeeds_past_the_sdk_default_page(mcp, store):
    _fill(store, OWNER, 150)
    store.add_row("m-newest", OWNER)  # the 151st fact: beyond limit=100

    out = await mcp.delete(memory_id="m-newest", user_id=OWNER)

    assert out == "deleted m-newest"
    mcp.delete_memory.assert_awaited_once_with("m-newest")


async def test_delete_checks_ownership_by_id_without_listing(mcp, store):
    _fill(store, OWNER, 150)

    assert await mcp.delete(memory_id="m-0149", user_id=OWNER) == "deleted m-0149"
    assert store.get_all_calls == []


async def test_delete_foreign_and_missing_ids_are_indistinguishable(mcp, store):
    _fill(store, OWNER, 3)
    _fill(store, OTHER, 3, prefix="other")

    foreign = await mcp.delete(memory_id="other-0001", user_id=OWNER)
    missing = await mcp.delete(memory_id="never-existed", user_id=OWNER)

    assert foreign == missing == "permission denied"
    mcp.delete_memory.assert_not_awaited()
    assert "other-0001" in store.rows


async def test_delete_in_the_owning_allow_listed_namespace_succeeds(mcp, store):
    _fill(store, OTHER, 3, prefix="other")

    assert await mcp.delete(memory_id="other-0002", user_id=OTHER) == "deleted other-0002"
    mcp.delete_memory.assert_awaited_once_with("other-0002")


async def test_delete_store_unavailable_fails_closed(mcp, mods, monkeypatch):
    _route_store(monkeypatch, mods, None)

    out = await mcp.delete(memory_id="m-0000", user_id=OWNER)

    assert out == "(mem0 delete failed: store unavailable; ownership could not be verified)"
    mcp.delete_memory.assert_not_awaited()


async def test_delete_lookup_error_fails_closed(mcp, store):
    _fill(store, OWNER, 3)
    store.get_error = RuntimeError("chroma unreachable")

    out = await mcp.delete(memory_id="m-0000", user_id=OWNER)

    assert out == "(mem0 delete failed: store unavailable; ownership could not be verified)"
    mcp.delete_memory.assert_not_awaited()


# ---------------------------------------------------------------------------
# Regression: list_all paging is unchanged
# ---------------------------------------------------------------------------


async def test_list_all_paging_unchanged(mcp, store):
    ids = _fill(store, OWNER, 150)

    out = await mcp.list_all(user_id=OWNER, limit=10, offset=20)

    assert store.get_all_calls == [{"user_id": OWNER, "limit": 30}]
    listed = [i for i in ids if f"[id={i}]" in out]
    assert listed == ids[20:30]
