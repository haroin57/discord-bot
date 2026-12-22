"""Parallel read-only MCP tool calls (issue #151 B3)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from services.claude_api import tool_concurrency, tool_execution, tool_loop
from services.claude_api.mcp_client import STATIC_MCP_TOOL_SCHEMAS
from services.claude_api.stall import StallWatchdog
from services.claude_api.tool_concurrency import (
    CONCURRENCY_SAFE_MCP_TOOLS,
    is_parallel_mcp_tool,
    mcp_server_limiter,
)
from services.claude_api.tool_loop import CONCURRENCY_SAFE_TOOLS, run_agent_loop

SEARCH_X = "mcp__x-scraper__search_x"
BRAVE = "mcp__brave-search__brave_web_search"
QUOTE = "mcp__yfj-quote__get_quote"
MEM0_ADD = "mcp__mem0__add"


def _safe(name: str) -> bool:
    # The batching condition tool_loop applies to each tool_use block.
    return name in CONCURRENCY_SAFE_TOOLS or is_parallel_mcp_tool(name)


@pytest.fixture(autouse=True)
def _flags(monkeypatch: pytest.MonkeyPatch):
    for name in (
        "TOOL_PARALLEL_MCP",
        "MCP_OWNER_TASKS",
        "TOOL_PARALLEL_MCP_PER_SERVER",
        "TOOL_TIMEOUT_OVERRIDES_DISABLED",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
async def watchdog():
    async with StallWatchdog(
        channel_id=1, status_callback=None,
        stall_threshold_s=999, idle_timeout_s=999, poll_interval_s=10,
    ) as wd:
        yield wd


class _Stream:
    def __init__(self, final):
        self._final = final

    async def __aenter__(self):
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


def _client(blocks):
    finals = iter([
        SimpleNamespace(content=blocks, stop_reason="tool_use"),
        SimpleNamespace(
            content=[SimpleNamespace(type="text", text="done")], stop_reason="end_turn",
        ),
    ])
    client = MagicMock()
    client.beta.messages.stream = lambda **_kw: _Stream(next(finals))
    return client


def _use(i: int, name: str):
    return SimpleNamespace(type="tool_use", id=f"t{i}", name=name, input={"i": i})


class _Tracker:
    def __init__(self, delay: float = 0.03) -> None:
        self.delay = delay
        self.active: dict[str, int] = {}
        self.peak: dict[str, int] = {}
        self.total = 0
        self.peak_total = 0
        self.events: list[tuple[str, int]] = []

    async def execute(self, name: str, args: dict) -> str:
        server = name.split("__")[1] if name.startswith("mcp__") else name
        self.active[server] = self.active.get(server, 0) + 1
        self.peak[server] = max(self.peak.get(server, 0), self.active[server])
        self.total += 1
        self.peak_total = max(self.peak_total, self.total)
        self.events.append(("start", args["i"]))
        await asyncio.sleep(self.delay)
        self.events.append(("end", args["i"]))
        self.active[server] -= 1
        self.total -= 1
        return f"r{args['i']}"

    def at(self, kind: str, i: int) -> int:
        return self.events.index((kind, i))


def _capped_execute(tracker: _Tracker):
    # What entry._execute_tool does around pool.call_tool: one limiter per turn.
    limit = mcp_server_limiter()

    async def execute(name: str, args: dict) -> str:
        async with limit(name):
            return await tracker.execute(name, args)

    return execute


async def _run(blocks, tracker: _Tracker, watchdog) -> list[dict]:
    history: list[dict] = []
    await run_agent_loop(
        "go", channel_id=1, history=history, system_prompt="s",
        tools_for_api=[], can_use_tool=lambda *_: (True, ""),
        execute_tool=_capped_execute(tracker), status_callback=None, max_turns=5,
        stall_watchdog=watchdog, api_client=_client(blocks),
        model="claude-opus-4-6", extra_betas=[],
    )
    return history[2]["content"]


async def test_read_only_mcp_batch_runs_concurrently_in_order(watchdog) -> None:
    tracker = _Tracker()
    results = await _run([_use(i, BRAVE) for i in range(3)], tracker, watchdog)
    assert tracker.peak_total == 3
    assert [r["tool_use_id"] for r in results] == ["t0", "t1", "t2"]
    assert [r["content"] for r in results] == ["r0", "r1", "r2"]


async def test_mixed_batch_keeps_partitioning(watchdog) -> None:
    tracker = _Tracker()
    blocks = [_use(0, SEARCH_X), _use(1, BRAVE), _use(2, MEM0_ADD), _use(3, QUOTE), _use(4, QUOTE)]
    results = await _run(blocks, tracker, watchdog)
    assert [r["tool_use_id"] for r in results] == ["t0", "t1", "t2", "t3", "t4"]
    # 0 and 1 overlap; 2 (a write) runs alone; 3 and 4 overlap after it.
    assert tracker.at("start", 1) < tracker.at("end", 0)
    assert tracker.at("start", 2) > max(tracker.at("end", 0), tracker.at("end", 1))
    assert min(tracker.at("start", 3), tracker.at("start", 4)) > tracker.at("end", 2)
    assert tracker.at("start", 4) < tracker.at("end", 3)


async def test_per_server_cap(watchdog, monkeypatch: pytest.MonkeyPatch) -> None:
    tracker = _Tracker()
    blocks = [_use(i, SEARCH_X) for i in range(5)] + [_use(i, BRAVE) for i in range(5, 11)]
    results = await _run(blocks, tracker, watchdog)
    assert tracker.peak["x-scraper"] == 2
    assert tracker.peak["brave-search"] == 4
    assert [r["content"] for r in results] == [f"r{i}" for i in range(11)]

    monkeypatch.setenv("TOOL_PARALLEL_MCP_PER_SERVER", "1")
    tracker = _Tracker()
    await _run([_use(i, SEARCH_X) for i in range(3)] + [_use(3, BRAVE)], tracker, watchdog)
    assert tracker.peak == {"x-scraper": 1, "brave-search": 1}
    assert tracker.peak_total == 2  # different servers still overlap


@pytest.mark.parametrize(
    ("env", "value"), [("TOOL_PARALLEL_MCP", "0"), ("MCP_OWNER_TASKS", "0")],
)
async def test_kill_switches_make_mcp_serial(
    watchdog, monkeypatch: pytest.MonkeyPatch, env: str, value: str,
) -> None:
    monkeypatch.setenv(env, value)
    tracker = _Tracker()
    results = await _run([_use(i, BRAVE) for i in range(3)], tracker, watchdog)
    assert tracker.peak_total == 1
    assert [r["content"] for r in results] == ["r0", "r1", "r2"]
    assert all(_safe(n) for n in ("Read", "Glob", "Grep", "Agent"))


async def test_destructive_mcp_tools_stay_serial(watchdog) -> None:
    names = [
        "mcp__x-scraper__delete_tweet",
        "mcp__x-scraper__bulk_delete_tweets",
        MEM0_ADD,
        "mcp__mem0__delete",
        "mcp__playwright__browser_navigate",
        "mcp__nature-remo__aircon_control",
    ]
    assert not any(_safe(n) for n in names)
    tracker = _Tracker()
    await _run([_use(i, n) for i, n in enumerate(names)], tracker, watchdog)
    assert tracker.peak_total == 1


def test_allowlist_is_exact_names_from_static_schemas() -> None:
    assert CONCURRENCY_SAFE_TOOLS == frozenset({"Read", "Glob", "Grep", "Agent"})
    static_names = {t["name"] for tools in STATIC_MCP_TOOL_SCHEMAS.values() for t in tools}
    assert CONCURRENCY_SAFE_MCP_TOOLS <= static_names
    servers = {n.split("__")[1] for n in CONCURRENCY_SAFE_MCP_TOOLS}
    assert not servers & {"playwright", "realestate", "nature-remo", "scholarly"}
    for word in ("add", "delete", "save", "control", "send", "log_"):
        assert not [n for n in CONCURRENCY_SAFE_MCP_TOOLS if n.split("__")[2].startswith(word)]


async def test_evidence_seq_follows_block_order_under_cap(
    watchdog, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tool_loop, "DELIB_DISTILL_ENABLED", False)

    class _Evidence:
        def __init__(self) -> None:
            self.n = 0
            self.records: dict[int, int] = {}

        def next_seq(self) -> int:
            self.n += 1
            return self.n

        async def add(self, *, seq, tool_input, **_kw):
            self.records[tool_input["i"]] = seq
            return SimpleNamespace()

    evidence = _Evidence()
    tracker = _Tracker()
    history: list[dict] = []
    await run_agent_loop(
        "go", channel_id=1, history=history, system_prompt="s",
        tools_for_api=[], can_use_tool=lambda *_: (True, ""),
        execute_tool=_capped_execute(tracker), status_callback=None, max_turns=5,
        stall_watchdog=watchdog, api_client=_client([_use(i, SEARCH_X) for i in range(4)]),
        model="claude-opus-4-6", extra_betas=[], evidence=evidence,
    )
    assert evidence.records == {0: 1, 1: 2, 2: 3, 3: 4}
    assert tracker.peak["x-scraper"] == 2


async def test_timeout_override(monkeypatch: pytest.MonkeyPatch) -> None:
    assert tool_concurrency.TOOL_TIMEOUT_OVERRIDES[SEARCH_X] == 120
    monkeypatch.setitem(tool_concurrency.TOOL_TIMEOUT_OVERRIDES, SEARCH_X, 0.01)

    async def slow(*_):
        await asyncio.sleep(0.1)
        return "late"

    async def run(name: str) -> dict:
        return await tool_execution._run_one_tool_inner(
            SimpleNamespace(id="t", name=name, input={}),
            can_use_tool=lambda *_: (True, ""), execute_tool=slow,
            tool_schemas={}, status_callback=None, tool_invocation_callback=None,
            turn=0, _tool_call_timeout_s=5,
        )

    timed_out = await run(SEARCH_X)
    assert timed_out["is_error"] is True
    assert "timed out after 0.01s" in timed_out["content"]
    assert (await run(BRAVE))["content"] == "late"  # no override: global timeout

    monkeypatch.setenv("TOOL_TIMEOUT_OVERRIDES_DISABLED", "1")
    assert (await run(SEARCH_X))["content"] == "late"
