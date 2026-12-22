"""Parallel read-only MCP tool calls (issue #151 B3)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from services.claude_api import entry, tool_concurrency, tool_loop
from services.claude_api.mcp_client import STATIC_MCP_TOOL_SCHEMAS
from services.claude_api.stall import StallWatchdog
from services.claude_api.tool_concurrency import (
    CONCURRENCY_SAFE_MCP_TOOLS,
    is_parallel_mcp_tool,
    mcp_server_cap,
)
from services.claude_api.tool_loop import CONCURRENCY_SAFE_TOOLS, run_agent_loop

SEARCH_X = "mcp__x-scraper__search_x"
BRAVE = "mcp__brave-search__brave_web_search"
QUOTE = "mcp__yfj-quote__get_quote"
MEM0_ADD = "mcp__mem0__add"
GET_TWEET = "mcp__x-scraper__get_tweet"  # same server as SEARCH_X, no override


def _safe(name: str) -> bool:
    # The batching condition tool_loop applies to each tool_use block.
    return name in CONCURRENCY_SAFE_TOOLS or is_parallel_mcp_tool(name)


@pytest.fixture(autouse=True)
def _flags(monkeypatch: pytest.MonkeyPatch):
    for name in (
        "TOOL_PARALLEL_MCP",
        "MCP_OWNER_TASKS",
        "TOOL_PARALLEL_MCP_PER_SERVER",
        "TOOL_PARALLEL_MCP_CAP_BRAVE_SEARCH",
        "TOOL_PARALLEL_MCP_CAP_X_SCRAPER",
        "TOOL_TIMEOUT_OVERRIDES_DISABLED",
    ):
        monkeypatch.delenv(name, raising=False)
    # A short backstop, so a slot that is never given back fails a test in
    # seconds instead of queueing for the production 360 s.
    monkeypatch.setattr(tool_loop, "TOOL_CALL_TIMEOUT_S", 5)
    monkeypatch.setattr(tool_concurrency, "TOOL_CALL_TIMEOUT_S", 5)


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
    """Stands in for McpPool.call_tool and records overlap per server."""

    def __init__(
        self,
        delay: float = 0.03,
        delays: dict | None = None,
        gates: dict[int, asyncio.Event] | None = None,
    ) -> None:
        self.delay = delay
        self.delays = delays or {}
        # A gated call runs until its event is set (never, if nobody sets it).
        self.gates = gates or {}
        self.started: dict[int, asyncio.Event] = {}
        self.active: dict[str, int] = {}
        self.peak: dict[str, int] = {}
        self.total = 0
        self.peak_total = 0
        self.events: list[tuple[str, int]] = []

    async def call_tool(self, name: str, args: dict) -> str:
        server = name.split("__")[1]
        self.active[server] = self.active.get(server, 0) + 1
        self.peak[server] = max(self.peak.get(server, 0), self.active[server])
        self.total += 1
        self.peak_total = max(self.peak_total, self.total)
        self.events.append(("start", args["i"]))
        self.started_event(args["i"]).set()
        try:
            gate = self.gates.get(args["i"])
            if gate is not None:
                await gate.wait()
            else:
                await asyncio.sleep(self.delays.get(args["i"], self.delay))
        finally:
            self.active[server] -= 1
            self.total -= 1
        self.events.append(("end", args["i"]))
        return f"r{args['i']}"

    def started_event(self, i: int) -> asyncio.Event:
        return self.started.setdefault(i, asyncio.Event())

    def at(self, kind: str, i: int) -> int:
        return self.events.index((kind, i))


def _executor(tracker: _Tracker):
    # The executor call_with_tools hands to the loop, with the tracker as pool.
    return entry._make_execute_tool(
        tracker, None, channel_id=111, user_id=222, restricted=True,
    )


async def _run(blocks, tracker: _Tracker, watchdog, execute=None) -> list[dict]:
    history: list[dict] = []
    await run_agent_loop(
        "go", channel_id=1, history=history, system_prompt="s",
        tools_for_api=[], can_use_tool=lambda *_: (True, ""),
        execute_tool=execute or _executor(tracker), status_callback=None, max_turns=5,
        stall_watchdog=watchdog, api_client=_client(blocks),
        model="claude-opus-4-6", extra_betas=[],
    )
    return history[2]["content"]


async def test_read_only_mcp_batch_runs_concurrently_in_order(watchdog) -> None:
    tracker = _Tracker()
    results = await _run([_use(i, QUOTE) for i in range(3)], tracker, watchdog)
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
    blocks = (
        [_use(i, SEARCH_X) for i in range(5)]
        + [_use(i, BRAVE) for i in range(5, 8)]
        + [_use(i, QUOTE) for i in range(8, 14)]
    )
    results = await _run(blocks, tracker, watchdog)
    assert tracker.peak == {"x-scraper": 2, "brave-search": 1, "yfj-quote": 4}
    assert [r["content"] for r in results] == [f"r{i}" for i in range(14)]

    monkeypatch.setenv("TOOL_PARALLEL_MCP_PER_SERVER", "1")
    tracker = _Tracker()
    await _run([_use(i, SEARCH_X) for i in range(3)] + [_use(3, QUOTE)], tracker, watchdog)
    assert tracker.peak == {"x-scraper": 1, "yfj-quote": 1}
    assert tracker.peak_total == 2  # different servers still overlap


def test_server_cap_env(monkeypatch: pytest.MonkeyPatch) -> None:
    assert (mcp_server_cap("brave-search"), mcp_server_cap("x-scraper")) == (1, 2)
    assert mcp_server_cap("yfj-quote") == 4
    monkeypatch.setenv("TOOL_PARALLEL_MCP_CAP_BRAVE_SEARCH", "3")
    assert mcp_server_cap("brave-search") == 3
    monkeypatch.setenv("TOOL_PARALLEL_MCP_PER_SERVER", "2")  # still the ceiling
    assert mcp_server_cap("brave-search") == 2
    monkeypatch.setenv("TOOL_PARALLEL_MCP_CAP_BRAVE_SEARCH", "x")  # unparsable: default
    assert mcp_server_cap("brave-search") == 1


@pytest.mark.parametrize(
    ("env", "value"), [("TOOL_PARALLEL_MCP", "0"), ("MCP_OWNER_TASKS", "0")],
)
async def test_kill_switches_make_mcp_serial(
    watchdog, monkeypatch: pytest.MonkeyPatch, env: str, value: str,
) -> None:
    monkeypatch.setenv(env, value)
    tracker = _Tracker()
    results = await _run([_use(i, QUOTE) for i in range(3)], tracker, watchdog)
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
        execute_tool=_executor(tracker), status_callback=None, max_turns=5,
        stall_watchdog=watchdog, api_client=_client([_use(i, SEARCH_X) for i in range(4)]),
        model="claude-opus-4-6", extra_betas=[], evidence=evidence,
    )
    assert evidence.records == {0: 1, 1: 2, 2: 3, 3: 4}
    assert tracker.peak["x-scraper"] == 2


async def test_timeout_override(watchdog, monkeypatch: pytest.MonkeyPatch) -> None:
    assert tool_concurrency.TOOL_TIMEOUT_OVERRIDES[SEARCH_X] == 120
    monkeypatch.setitem(tool_concurrency.TOOL_TIMEOUT_OVERRIDES, SEARCH_X, 0.1)
    blocks = [_use(0, SEARCH_X), _use(1, QUOTE)]

    # Call 0 never finishes by itself: only its 0.1 s override can end it.
    tracker = _Tracker(delay=0.0, gates={0: asyncio.Event()})
    results = await _run(blocks, tracker, watchdog)
    assert results[0]["is_error"] is True
    assert results[0]["content"] == (
        f"<tool_use_error>{SEARCH_X} timed out after 0.1s</tool_use_error>"
    )
    assert results[1]["content"] == "r1"  # no override: global timeout

    monkeypatch.setenv("TOOL_TIMEOUT_OVERRIDES_DISABLED", "1")
    results = await _run(blocks, _Tracker(delay=0.3), watchdog)
    assert [r["content"] for r in results] == ["r0", "r1"]


async def test_queue_wait_does_not_count_toward_tool_timeout(
    watchdog, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Cap 2: two get_tweet calls (no override) hold both x-scraper slots for
    # twice search_x's 0.5 s override. The two search_x calls queued behind
    # them then run at once and must not count the queue.
    monkeypatch.setitem(tool_concurrency.TOOL_TIMEOUT_OVERRIDES, SEARCH_X, 0.5)
    release = asyncio.Event()
    tracker = _Tracker(delay=0.0, gates={0: release, 1: release})
    blocks = [_use(0, GET_TWEET), _use(1, GET_TWEET), _use(2, SEARCH_X), _use(3, SEARCH_X)]
    run = asyncio.create_task(_run(blocks, tracker, watchdog))
    await asyncio.wait_for(
        asyncio.gather(tracker.started_event(0).wait(), tracker.started_event(1).wait()), 5,
    )
    await asyncio.sleep(1.0)  # a slow machine only makes the queue longer
    assert ("start", 2) not in tracker.events
    assert ("start", 3) not in tracker.events
    release.set()
    results = await asyncio.wait_for(run, 5)
    assert [r["content"] for r in results] == ["r0", "r1", "r2", "r3"]
    assert tracker.peak["x-scraper"] == 2


async def test_timed_out_call_frees_its_slot(watchdog, monkeypatch: pytest.MonkeyPatch) -> None:
    # One x-scraper slot. Call 0 never finishes and is ended by its 0.2 s
    # override; call 1 (no override) runs only if that gave the slot back.
    monkeypatch.setenv("TOOL_PARALLEL_MCP_CAP_X_SCRAPER", "1")
    monkeypatch.setitem(tool_concurrency.TOOL_TIMEOUT_OVERRIDES, SEARCH_X, 0.2)
    tracker = _Tracker(delay=0.0, gates={0: asyncio.Event()})
    results = await _run([_use(0, SEARCH_X), _use(1, GET_TWEET)], tracker, watchdog)
    assert results[0]["content"] == (
        f"<tool_use_error>{SEARCH_X} timed out after 0.2s</tool_use_error>"
    )
    assert results[1]["content"] == "r1"
    assert tracker.peak["x-scraper"] == 1


async def test_call_without_a_slot_did_not_run() -> None:
    # Called directly, with no outer timeout: only the queue limit (the 0.5 s
    # backstop minus its margin) can end the wait.
    slot = asyncio.Semaphore(1)
    await slot.acquire()  # another call holds the only slot
    calls: list[int] = []

    async def call() -> str:
        calls.append(1)
        return "r"

    with pytest.raises(tool_concurrency.McpToolNotRun) as info:
        await tool_concurrency.call_mcp_limited(
            lambda _name: slot, BRAVE, call, backstop_s=0.5,
        )
    assert str(info.value) == f"{BRAVE} did not run: no free slot on its server within 0.45s"
    assert calls == []
    # It gave back nothing: one release and one acquire leave the slot taken.
    slot.release()
    await slot.acquire()
    assert slot.locked()


async def test_loop_reports_a_call_that_never_got_a_slot(
    watchdog, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The slot stays taken. The queue limit comes from a 0.5 s backstop while
    # the loop's own backstop stays at 5 s, so only the queue limit can fire.
    held = asyncio.Semaphore(1)
    await held.acquire()
    monkeypatch.setattr(entry, "mcp_server_limiter", lambda: (lambda _name: held))
    monkeypatch.setattr(tool_concurrency, "TOOL_CALL_TIMEOUT_S", 0.5)
    tracker = _Tracker()
    results = await _run([_use(0, BRAVE)], tracker, watchdog)
    assert results[0]["is_error"] is True
    assert results[0]["content"] == (
        f"<tool_use_error>{BRAVE} did not run: no free slot on its server "
        "within 0.45s</tool_use_error>"
    )
    assert tracker.events == []


async def test_timeout_error_raised_by_the_call_is_not_ours() -> None:
    slot = asyncio.Semaphore(1)

    async def call() -> str:
        raise TimeoutError("upstream read timed out")

    # McpToolTimeout is not a TimeoutError, so this also proves no relabel.
    with pytest.raises(TimeoutError, match="upstream read timed out"):
        await tool_concurrency.call_mcp_limited(
            lambda _name: slot, SEARCH_X, call, backstop_s=5,
        )
    assert not slot.locked()


async def test_cancellation_frees_slots() -> None:
    tracker = _Tracker(delay=0.02, gates={0: asyncio.Event(), 1: asyncio.Event()})
    execute = _executor(tracker)
    running = asyncio.create_task(execute(BRAVE, {"i": 0}))
    queued = asyncio.create_task(execute(BRAVE, {"i": 1}))
    # Call 0 holds the only slot; call 1 was scheduled before this resumes,
    # so it is waiting for the slot.
    await asyncio.wait_for(tracker.started_event(0).wait(), 5)
    queued.cancel()
    running.cancel()
    for task in (queued, running):
        with pytest.raises(asyncio.CancelledError):
            await task
    assert ("start", 1) not in tracker.events

    tracker.peak.clear()
    done = await asyncio.wait_for(
        asyncio.gather(execute(BRAVE, {"i": 2}), execute(BRAVE, {"i": 3})), 5,
    )
    assert done == ["r2", "r3"]
    assert tracker.peak == {"brave-search": 1}


@pytest.mark.parametrize(("parallel", "peak"), [("1", 3), ("0", 1)])
async def test_text_form_rescue_uses_the_same_rules(
    monkeypatch: pytest.MonkeyPatch, parallel: str, peak: int,
) -> None:
    monkeypatch.setenv("TOOL_PARALLEL_MCP", parallel)
    names = [QUOTE, QUOTE, SEARCH_X]
    turn_text = "".join(
        f'<invoke name="{name}">\n<parameter name="i">{i}</parameter>\n</invoke>\n'
        for i, name in enumerate(names)
    )
    history: list[dict] = [{"role": "assistant", "content": turn_text}]
    tracker = _Tracker()
    results = await tool_loop._attempt_text_invoke_rescue(
        turn_text, history=history,
        tools_for_api=[{"name": QUOTE}, {"name": SEARCH_X}], tool_schemas={},
        can_use_tool=lambda *_: (True, ""), execute_tool=_executor(tracker),
        status_callback=None, tool_invocation_callback=None, channel_id=1, turn=0,
    )
    assert results is not None
    assert [r["content"] for r in results] == ["r0", "r1", "r2"]
    assert tracker.peak_total == peak
