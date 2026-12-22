"""Lazy spawn for static-schema MCP servers and the session key bound (#151 A2)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from services.claude_api import entry
from services.claude_api import session_store
from services.claude_api import tool_catalog as tc
from services.claude_api.mcp_client import STATIC_MCP_TOOL_SCHEMAS
from services.session import SessionInfo

_STATIC_KEY = "google-maps"
_NO_SCHEMA_KEY = "no-schema-server"


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch):
    tc._reset_for_test()
    monkeypatch.delenv("MCP_LAZY_STATIC_SPAWN", raising=False)
    monkeypatch.delenv("MCP_SESSION_KEYS_MAX", raising=False)
    monkeypatch.delenv("TOOL_HOT_SET_STABLE", raising=False)
    yield
    tc._reset_for_test()


def _live_handle(key: str) -> SimpleNamespace:
    """A live handle listing the same tools as the static dump (live text)."""
    return SimpleNamespace(
        key=key,
        tools=[
            SimpleNamespace(
                name=tool["name"].split("__", 2)[2],
                description="live text",
                inputSchema={"type": "object", "properties": {}},
            )
            for tool in STATIC_MCP_TOOL_SCHEMAS[key]
        ],
    )


def _build(*, live: dict, lazy: set[str] | None, tool_search: bool) -> list[dict]:
    return tc.build_advertised_tools(
        restricted=False,
        live_handles=live,
        always_keys={"mem0"},
        hot_keys={"mem0", _STATIC_KEY},
        user_id=None,
        tool_search_enabled=tool_search,
        agent_tool_schema=None,
        lazy_static_keys=lazy,
    )


def test_static_schema_servers_are_not_eager(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _STATIC_KEY in STATIC_MCP_TOOL_SCHEMAS
    assert _NO_SCHEMA_KEY not in STATIC_MCP_TOOL_SCHEMAS
    chosen = {_STATIC_KEY: {}, "mem0": {}, _NO_SCHEMA_KEY: {}}
    assert entry._eager_mcp_keys(chosen, {"mem0"}) == [_NO_SCHEMA_KEY]
    monkeypatch.setenv("MCP_LAZY_STATIC_SPAWN", "0")
    assert entry._eager_mcp_keys(chosen, {"mem0"}) == [_STATIC_KEY, _NO_SCHEMA_KEY]


def test_tool_search_off_advertises_same_tools_from_static_schema() -> None:
    legacy = _build(live={_STATIC_KEY: _live_handle(_STATIC_KEY)}, lazy=None, tool_search=False)
    lazy = _build(live={}, lazy={_STATIC_KEY}, tool_search=False)
    assert {t["name"] for t in lazy} == {t["name"] for t in legacy}
    static_names = {t["name"] for t in STATIC_MCP_TOOL_SCHEMAS[_STATIC_KEY]}
    lazy_maps = [t for t in lazy if t["name"] in static_names]
    assert lazy_maps == [dict(t) for t in STATIC_MCP_TOOL_SCHEMAS[_STATIC_KEY]]


def test_tool_search_off_rebuild_ignores_handle_spawned_by_a_call() -> None:
    before = _build(live={}, lazy={_STATIC_KEY}, tool_search=False)
    after = _build(live={_STATIC_KEY: _live_handle(_STATIC_KEY)}, lazy={_STATIC_KEY}, tool_search=False)
    assert after == before
    names = [t["name"] for t in after]
    assert len(names) == len(set(names))


def test_stable_hot_set_prefix_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    """Production (TOOL_SEARCH on, TOOL_HOT_SET_STABLE=1): no cache rebuild."""
    monkeypatch.setenv("TOOL_HOT_SET_STABLE", "1")
    eager = _build(live={_STATIC_KEY: _live_handle(_STATIC_KEY)}, lazy=None, tool_search=True)
    lazy = _build(live={}, lazy={_STATIC_KEY}, tool_search=True)
    assert lazy == eager


def test_unstable_hot_set_switches_to_static_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """TOOL_SEARCH on, TOOL_HOT_SET_STABLE=0: same tools, static text (one rebuild)."""
    monkeypatch.setenv("TOOL_HOT_SET_STABLE", "0")
    eager = _build(live={_STATIC_KEY: _live_handle(_STATIC_KEY)}, lazy=None, tool_search=True)
    lazy = _build(live={}, lazy={_STATIC_KEY}, tool_search=True)
    assert lazy != eager
    assert {t.get("name") for t in lazy} == {t.get("name") for t in eager}
    assert not any(t.get("description") == "live text" for t in lazy)


# --- MCP_SESSION_KEYS_MAX -------------------------------------------------


@pytest.fixture
def session(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(session_store, "_session_called_mcp_keys", {})
    info = SessionInfo(session_id="s", mcp_server_keys=[])
    monkeypatch.setattr(entry, "get_session", lambda channel_id, user_id: info)
    monkeypatch.setattr(entry, "_is_session_fresh", lambda channel_id, user_id: True)
    monkeypatch.setattr(entry, "set_session", lambda channel_id, user_id, value: None)
    return info


def _extra(n: int) -> list[str]:
    return [f"srv-{i:02d}" for i in range(n)]


def test_session_keys_bounded_at_merge(session: SessionInfo) -> None:
    session.mcp_server_keys = sorted(["mem0", *_extra(10)])
    session_store._record_called_mcp_key(111, 222, "srv-00")
    entry._resolve_session({}, 111, {"new-a", "new-b"}, 222)
    kept = set(session.mcp_server_keys)
    # 12 non-always keys -> 10: the two lowest never-called, unchosen keys go.
    assert kept == {"mem0", "srv-00", "new-a", "new-b", *_extra(10)[3:]}


def test_session_keys_cap_never_evicts_chosen_or_called(
    session: SessionInfo, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MCP_SESSION_KEYS_MAX", "1")
    session.mcp_server_keys = ["mem0", "srv-00", "srv-01"]
    session_store._record_called_mcp_key(111, 222, "srv-00")
    session_store._record_called_mcp_key(111, 222, "srv-01")
    entry._resolve_session({}, 111, {"new-a"}, 222)
    assert session.mcp_server_keys == ["mem0", "new-a", "srv-00", "srv-01"]


def test_session_keys_unbounded_when_zero(
    session: SessionInfo, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MCP_SESSION_KEYS_MAX", "0")
    session.mcp_server_keys = _extra(12)
    entry._resolve_session({}, 111, {"new-a"}, 222)
    assert set(session.mcp_server_keys) == {*_extra(12), "new-a"}


def test_called_keys_follow_session_freshness(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_store, "_session_called_mcp_keys", {})
    monkeypatch.setattr(session_store, "_session_timestamps", {})
    monkeypatch.setattr(session_store, "_session_sticky_model", {})
    session_store._record_called_mcp_key(111, 222, "srv-00")
    assert session_store._called_mcp_keys(111, 222) == {"srv-00"}
    session_store._clear_session_time(111, 222)
    assert session_store._called_mcp_keys(111, 222) == set()

    # A turn that never recorded a timestamp is dropped one TTL later.
    now = 1_000_000.0
    monkeypatch.setattr(session_store, "time", SimpleNamespace(time=lambda: now))
    session_store._record_called_mcp_key(333, None, "srv-01")
    later = now + session_store.SESSION_TTL_S + 1
    monkeypatch.setattr(session_store, "time", SimpleNamespace(time=lambda: later))
    session_store._record_session_time(444, None)
    assert session_store._called_mcp_keys(333, None) == set()
