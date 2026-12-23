"""Kept MCP servers across turns (issue #151 B4).

Transports are replaced by in-memory streams with a real FastMCP server
behind them, so the real ``_spawn_one`` and ``ClientSession`` run in the
owner tasks. No subprocess is used; a fake process object stands in for the
stdio child so that "the child exited" can be simulated.
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import AsyncExitStack, asynccontextmanager

import anyio
import pytest
from mcp.server.fastmcp import FastMCP
from mcp.shared.exceptions import McpError
from mcp.shared.memory import create_client_server_memory_streams
from mcp.types import CONNECTION_CLOSED, ErrorData

from bot_pipeline.runtime import RuntimeResources
from services.claude_api import entry, mcp_client, tool_concurrency
from services.claude_api.mcp_client import McpPool
from services.claude_api.tool_concurrency import CONCURRENCY_SAFE_MCP_TOOLS, McpToolNotRun

# One read-only tool (from the parallel-safe list) per server used here.
_READ = {
    "x-scraper": "search_x",
    "yfj-quote": "get_quote",
    "nikkei-indexes": "list_known_indexes",
    "brave-search": "brave_web_search",
    "context7": "query-docs",
}


class _FakeProcess:
    pid = 0

    def __init__(self) -> None:
        self.returncode: int | None = None


class _Recorder:
    def __init__(self) -> None:
        self.entered_in: list[str] = []
        self.exited_in: list[str] = []
        self.processes: dict[str, _FakeProcess] = {}
        self.calls = 0
        self.registry = mcp_client._KeptServers()
        self.registered: list[asyncio.Task] = []
        self.slow_started = asyncio.Event()


def _task_name() -> str:
    task = asyncio.current_task()
    assert task is not None
    return task.get_name()


def _fake_server(rec: _Recorder):
    server = FastMCP("fake")

    def echo(text: str) -> str:
        rec.calls += 1
        return text

    for name in ("echo", *sorted(set(_READ.values()))):
        server.add_tool(echo, name=name)

    @server.tool()
    async def slow(seconds: float) -> str:
        rec.slow_started.set()
        await anyio.sleep(seconds)
        return "done"

    return server._mcp_server


@pytest.fixture
async def rec(monkeypatch: pytest.MonkeyPatch):
    recorder = _Recorder()

    @asynccontextmanager
    async def memory_transport(argv, *, env, cwd, deadline, process_observer=None):
        recorder.entered_in.append(_task_name())
        if process_observer is not None:
            process = _FakeProcess()
            recorder.processes[argv[0]] = process
            process_observer(process)
        server = _fake_server(recorder)
        async with create_client_server_memory_streams() as (client, served):
            async with anyio.create_task_group() as tg:
                tg.start_soon(
                    server.run, served[0], served[1],
                    server.create_initialization_options(),
                )
                try:
                    yield client
                finally:
                    recorder.exited_in.append(_task_name())
                    tg.cancel_scope.cancel()

    @asynccontextmanager
    async def http_transport(url, headers=None):
        async with memory_transport([url], env={}, cwd=None, deadline=0) as client:
            yield client[0], client[1], lambda: None

    monkeypatch.setattr(mcp_client, "managed_stdio_client", memory_transport)
    monkeypatch.setattr(mcp_client, "streamablehttp_client", http_transport)
    monkeypatch.setattr(mcp_client, "_HAS_HTTP_TRANSPORT", True)
    monkeypatch.setattr(mcp_client, "_kept_servers", recorder.registry)
    monkeypatch.setattr(mcp_client, "_kept_task_registrar", recorder.registered.append)
    monkeypatch.setattr(mcp_client, "_memory_use", lambda: None)
    monkeypatch.setattr(mcp_client, "_memory_log", mcp_client._LogLimiter(60.0))
    for name in (
        "MCP_OWNER_TASKS", "MCP_LAZY_STATIC_SPAWN", "MCP_POOL_PERSIST",
        "MCP_POOL_PERSIST_KEYS", "MCP_POOL_IDLE_TTL_S", "MCP_POOL_MAX_STDIO",
        "TOOL_PARALLEL_MCP_PER_SERVER", "TOOL_TIMEOUT_OVERRIDES_DISABLED",
    ):
        monkeypatch.delenv(name, raising=False)
    yield recorder
    await recorder.registry.close_all()
    # Nothing kept by a test may outlive it: no owner task, no TTL timer.
    leftover = [task for task in recorder.registered if not task.done()]
    for task in leftover:
        task.cancel()
    await asyncio.gather(*leftover, return_exceptions=True)
    assert leftover == []
    assert recorder.registry._entries == {}


def _stdio(name: str, **extra) -> dict:
    return {"command": name, "startup_timeout": 5, **extra}


def _http(url: str) -> dict:
    return {"type": "http", "url": url, "startup_timeout": 5}


def _read_only(*names: str):
    """Treat ``mcp__<name>__echo`` (and slow) as read-only for these servers."""
    extra = {f"mcp__{n}__{tool}" for n in names for tool in ("echo", "slow")}
    return frozenset(CONCURRENCY_SAFE_MCP_TOOLS | extra)


async def _turn(
    configs: dict, *servers: str, persist: bool = True, tool: str | None = None,
) -> list[str]:
    async with AsyncExitStack() as stack:
        pool = McpPool(stack=stack, available_configs=configs, persist=persist)
        return [
            await pool.call_tool(
                f"mcp__{server}__{tool or _READ.get(server, 'echo')}", {"text": server},
            )
            for server in servers
        ]


def _kept(rec: _Recorder) -> set[str]:
    return set(rec.registry._entries)


async def _until(condition, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition not reached"
        await asyncio.sleep(0.01)


async def test_kept_server_is_reused_by_the_next_turn(rec: _Recorder) -> None:
    configs = {"x-scraper": _stdio("x-scraper")}
    assert await _turn(configs, "x-scraper") == ["x-scraper"]
    assert rec.exited_in == []
    assert _kept(rec) == {"x-scraper"}
    assert await _turn(configs, "x-scraper") == ["x-scraper"]

    assert rec.entered_in == ["mcp-owner:x-scraper"]
    await rec.registry.close_all()
    assert rec.exited_in == ["mcp-owner:x-scraper"]


async def test_server_not_called_is_not_kept(rec: _Recorder) -> None:
    async with AsyncExitStack() as stack:
        pool = McpPool(
            stack=stack, available_configs={"x-scraper": _stdio("x-scraper")},
            persist=True,
        )
        await pool.spawn_eager(["x-scraper"])

    assert rec.exited_in == ["mcp-owner:x-scraper"]
    assert _kept(rec) == set()


async def test_idle_ttl_closes_in_owner_task(
    rec: _Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCP_POOL_IDLE_TTL_S", "0.05")
    await _turn({"x-scraper": _stdio("x-scraper")}, "x-scraper")

    await _until(lambda: rec.exited_in)
    assert rec.exited_in == ["mcp-owner:x-scraper"]
    assert _kept(rec) == set()


async def test_stdio_bound_closes_least_recently_used(
    rec: _Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCP_POOL_MAX_STDIO", "2")
    names = ("x-scraper", "yfj-quote", "nikkei-indexes")
    configs = {name: _stdio(name) for name in names}
    for name in names:
        await _turn(configs, name)

    await _until(lambda: rec.exited_in)
    assert rec.exited_in == ["mcp-owner:x-scraper"]
    assert _kept(rec) == {"yfj-quote", "nikkei-indexes"}
    await _turn(configs, "yfj-quote", "nikkei-indexes")
    assert len(rec.entered_in) == 3


async def test_http_servers_use_the_same_allowlist(
    rec: _Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCP_POOL_MAX_STDIO", "0")  # HTTP takes no stdio slot
    configs = {"brave-search": _http("brave"), "context7": _http("docs")}
    await _turn(configs, "brave-search", "context7")
    assert _kept(rec) == {"brave-search"}  # context7 is not on the list
    assert rec.exited_in == ["mcp-owner:context7"]

    await rec.registry.close_all()
    monkeypatch.setenv("MCP_POOL_PERSIST_KEYS", "")
    await _turn(configs, "brave-search")
    assert _kept(rec) == set()
    assert len(rec.entered_in) == 3
    assert len(rec.exited_in) == 3


async def test_config_change_spawns_fresh_and_closes_old(rec: _Recorder) -> None:
    await _turn({"x-scraper": _stdio("x-scraper")}, "x-scraper")
    changed = {"x-scraper": _stdio("x-scraper", args=["--other"])}
    await _turn(changed, "x-scraper")

    assert len(rec.entered_in) == 2
    assert rec.exited_in == ["mcp-owner:x-scraper"]
    assert _kept(rec) == {"x-scraper"}
    await _turn(changed, "x-scraper")
    assert len(rec.entered_in) == 2


async def test_never_kept_servers(
    rec: _Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = [
        "mem0", "playwright", "realestate", "nature-remo", "github", "inshi-vault",
        "kanae-alarm", "agentic-inbox", "yfj-quote",
    ]
    # Listed and called read-only: only the never-list (or the per-request
    # observation env) stops them.
    monkeypatch.setenv("MCP_POOL_PERSIST_KEYS", ",".join(names))
    monkeypatch.setattr(tool_concurrency, "CONCURRENCY_SAFE_MCP_TOOLS", _read_only(*names))
    configs = {name: _stdio(name) for name in names[:6]}
    configs.update({"kanae-alarm": _http("alarm"), "agentic-inbox": _http("inbox")})
    configs["yfj-quote"] = _stdio("yfj-quote", env={"OBS_SPEAKER_USER_ID": "111"})
    await _turn(configs, *configs, tool="echo")

    assert len(rec.exited_in) == len(configs)
    assert _kept(rec) == set()


def test_user_gated_servers_are_in_the_never_list() -> None:
    from services.claude_api.tool_catalog import _GATED_SERVERS

    assert set(_GATED_SERVERS) <= mcp_client._NEVER_PERSIST_KEYS
    assert {"mem0", "playwright", "github", "inshi-vault"} <= mcp_client._NEVER_PERSIST_KEYS
    default = set(mcp_client._DEFAULT_PERSIST_KEYS.split(","))
    assert default == {
        "x-scraper", "yfj-quote", "nikkei-indexes", "polymarket", "minkabu-fx",
        "brave-search",
    }


async def test_server_with_a_non_read_only_call_is_not_kept(rec: _Recorder) -> None:
    configs = {"x-scraper": _stdio("x-scraper")}
    await _turn(configs, "x-scraper")
    assert _kept(rec) == {"x-scraper"}

    # The kept server is borrowed, then serves a call outside the read-only
    # list: it closes when the turn ends.
    async with AsyncExitStack() as stack:
        pool = McpPool(stack=stack, available_configs=configs, persist=True)
        await pool.call_tool("mcp__x-scraper__search_x", {"text": "a"})
        await pool.call_tool("mcp__x-scraper__echo", {"text": "b"})

    assert rec.entered_in == ["mcp-owner:x-scraper"]
    await _until(lambda: rec.exited_in)
    assert _kept(rec) == set()

    await _turn(configs, "x-scraper", tool="echo")  # fresh owner, not kept
    assert len(rec.entered_in) == 2
    assert len(rec.exited_in) == 2
    assert _kept(rec) == set()


async def test_without_a_registrar_nothing_is_kept(
    rec: _Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcp_client, "_kept_task_registrar", None)
    await _turn({"x-scraper": _stdio("x-scraper"), "brave-search": _http("b")},
                "x-scraper", "brave-search")

    assert sorted(rec.exited_in) == ["mcp-owner:brave-search", "mcp-owner:x-scraper"]
    assert _kept(rec) == set()


@pytest.mark.parametrize("how", ["timeout", "cancel"])
async def test_cancelled_or_timed_out_call_is_not_kept(
    rec: _Recorder, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    monkeypatch.setattr(
        tool_concurrency, "CONCURRENCY_SAFE_MCP_TOOLS", _read_only("x-scraper"),
    )
    async with AsyncExitStack() as stack:
        pool = McpPool(
            stack=stack, available_configs={"x-scraper": _stdio("x-scraper")},
            persist=True,
        )
        # The deadline is armed only once the tool call is running on the
        # server, so neither path can end the call while it is still spawning.
        deadline = asyncio.timeout(None)

        async def bounded() -> str:
            async with deadline:
                return await pool.call_tool("mcp__x-scraper__slow", {"seconds": 30})

        task = asyncio.create_task(bounded())
        await asyncio.wait_for(rec.slow_started.wait(), 5)
        if how == "timeout":
            deadline.reschedule(asyncio.get_running_loop().time())
            with pytest.raises(TimeoutError):
                await task
        else:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    assert rec.exited_in == ["mcp-owner:x-scraper"]
    assert _kept(rec) == set()


async def test_transport_error_is_not_kept_and_not_retried(rec: _Recorder) -> None:
    async with AsyncExitStack() as stack:
        pool = McpPool(
            stack=stack, available_configs={"x-scraper": _stdio("x-scraper")},
            persist=True,
        )
        assert await pool.call_tool("mcp__x-scraper__search_x", {"text": "a"}) == "a"

        async def broken(*_args, **_kwargs):
            raise anyio.ClosedResourceError

        pool.handles["x-scraper"].session.call_tool = broken
        with pytest.raises(RuntimeError, match=r"'x-scraper' lost its connection"):
            await pool.call_tool("mcp__x-scraper__search_x", {"text": "b"})

    assert rec.calls == 1
    assert rec.exited_in == ["mcp-owner:x-scraper"]
    assert _kept(rec) == set()


async def test_exited_child_is_not_lent(rec: _Recorder) -> None:
    configs = {"x-scraper": _stdio("x-scraper")}
    await _turn(configs, "x-scraper")
    rec.processes["x-scraper"].returncode = 1
    await _turn(configs, "x-scraper")

    assert len(rec.entered_in) == 2
    await _until(lambda: rec.exited_in)
    assert rec.exited_in == ["mcp-owner:x-scraper"]
    assert _kept(rec) == {"x-scraper"}


async def test_borrowed_server_that_exits_mid_turn_is_replaced(rec: _Recorder) -> None:
    configs = {"x-scraper": _stdio("x-scraper")}
    await _turn(configs, "x-scraper")
    first = rec.processes["x-scraper"]
    async with AsyncExitStack() as stack:
        pool = McpPool(stack=stack, available_configs=configs, persist=True)
        assert await pool.call_tool("mcp__x-scraper__search_x", {"text": "a"}) == "a"
        first.returncode = 1  # the kept child exits between two calls
        assert await pool.call_tool("mcp__x-scraper__search_x", {"text": "b"}) == "b"

        assert rec.entered_in == ["mcp-owner:x-scraper"] * 2
        await _until(lambda: rec.exited_in)  # the dead one closes now
        assert rec.exited_in == ["mcp-owner:x-scraper"]
        assert _kept(rec) == set()

    # The fresh server served read-only calls only, so it is kept.
    assert _kept(rec) == {"x-scraper"}
    assert rec.processes["x-scraper"] is not first


async def test_own_server_whose_child_exits_is_replaced(rec: _Recorder) -> None:
    configs = {"x-scraper": _stdio("x-scraper")}
    async with AsyncExitStack() as stack:
        pool = McpPool(stack=stack, available_configs=configs, persist=True)
        assert await pool.call_tool("mcp__x-scraper__search_x", {"text": "a"}) == "a"
        rec.processes["x-scraper"].returncode = 1
        assert await pool.call_tool("mcp__x-scraper__search_x", {"text": "b"}) == "b"
        assert rec.entered_in == ["mcp-owner:x-scraper"] * 2

    # The one whose child exited closed with the turn; the fresh one is kept.
    assert rec.exited_in == ["mcp-owner:x-scraper"]
    assert _kept(rec) == {"x-scraper"}


async def test_lost_connection_names_the_server_and_spawns_fresh(rec: _Recorder) -> None:
    configs = {"x-scraper": _stdio("x-scraper", args=["--flag"], env={"API_KEY": "222"})}
    await _turn(configs, "x-scraper")
    async with AsyncExitStack() as stack:
        pool = McpPool(stack=stack, available_configs=configs, persist=True)
        assert await pool.call_tool("mcp__x-scraper__search_x", {"text": "a"}) == "a"

        async def closed(*_args, **_kwargs):
            raise McpError(ErrorData(code=CONNECTION_CLOSED, message="Connection closed"))

        pool.handles["x-scraper"].session.call_tool = closed
        with pytest.raises(RuntimeError) as info:
            await pool.call_tool("mcp__x-scraper__search_x", {"text": "b"})
        # Name and error type only: no command line, no env.
        assert str(info.value) == (
            "MCP server 'x-scraper' lost its connection during the call "
            "(McpError); the call was not retried"
        )
        assert await pool.call_tool("mcp__x-scraper__search_x", {"text": "c"}) == "c"
        assert len(rec.entered_in) == 2

    await _until(lambda: len(rec.exited_in) == 2)
    assert _kept(rec) == set()  # a call failed: nothing is kept past the turn


async def test_kept_server_without_ping_answer_is_replaced(
    rec: _Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    configs = {"x-scraper": _stdio("x-scraper")}
    await _turn(configs, "x-scraper")
    kept = rec.registry._entries["x-scraper"]

    async def no_answer():
        raise RuntimeError("no answer")

    monkeypatch.setattr(kept.handle.session, "send_ping", no_answer)
    assert await _turn(configs, "x-scraper") == ["x-scraper"]

    assert len(rec.entered_in) == 2
    await _until(lambda: rec.exited_in)
    assert rec.exited_in == ["mcp-owner:x-scraper"]


async def test_shutdown_closes_kept_servers_before_cancelling(
    rec: _Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_browser() -> None:
        return None

    closed_by_hook: list[bool] = []

    async def hook() -> None:
        await mcp_client.close_kept_servers()
        closed_by_hook.append(all(task.done() for task in owners))

    resources = RuntimeResources(
        background_tasks=set(), close_browser=no_browser, before_cancel=hook,
    )
    owners: list[asyncio.Task] = []

    def register(task: asyncio.Task) -> asyncio.Task:
        owners.append(task)
        return resources.register_task(task)

    monkeypatch.setattr(mcp_client, "_kept_task_registrar", register)
    configs = {"x-scraper": _stdio("x-scraper"), "brave-search": _http("brave")}
    await _turn(configs, "x-scraper", "brave-search")
    assert _kept(rec) == {"x-scraper", "brave-search"}

    await resources.close()

    assert sorted(rec.exited_in) == ["mcp-owner:brave-search", "mcp-owner:x-scraper"]
    assert _kept(rec) == set()
    # Stopped by request_stop() in the hook, before the shutdown cancel.
    assert len(owners) == 2
    assert closed_by_hook == [True]
    assert not any(task.cancelled() for task in owners)


def test_bot_wires_kept_servers_into_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    # bot sets the registrar at import; keep that out of later tests.
    monkeypatch.setattr(mcp_client, "_kept_task_registrar", None)
    import bot

    hook = bot._runtime_resources._before_cancel
    assert (hook.__module__, hook.__qualname__) == (
        "services.claude_api.mcp_client", "close_kept_servers",
    )


async def test_before_cancel_hook_runs_after_the_fence_and_before_cancel() -> None:
    async def no_browser() -> None:
        return None

    seen: dict[str, object] = {}
    background: set[asyncio.Task] = set()

    async def hook() -> None:
        seen["background_running"] = not worker.done()
        with pytest.raises(RuntimeError):
            resources.register_task(asyncio.create_task(asyncio.sleep(0)))
        seen["fenced"] = True

    resources = RuntimeResources(
        background_tasks=background, close_browser=no_browser, before_cancel=hook,
    )
    worker = resources.create(asyncio.sleep(30), name="worker")
    await resources.close()

    assert seen == {"background_running": True, "fenced": True}
    assert worker.cancelled()


async def test_before_cancel_hook_is_bounded_by_the_force_window() -> None:
    async def no_browser() -> None:
        return None

    stuck = asyncio.Event()

    async def hook() -> None:
        await stuck.wait()

    resources = RuntimeResources(
        background_tasks=set(), close_browser=no_browser,
        force_cancel_timeout_s=0.2, before_cancel=hook,
    )
    started = time.monotonic()
    await asyncio.wait_for(resources.close(), 5)
    assert time.monotonic() - started < 2


async def test_unavailable_or_disabled_server_is_not_lent(
    rec: _Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    configs = {"x-scraper": _stdio("x-scraper")}
    await _turn(configs, "x-scraper")

    with pytest.raises(KeyError):
        await _turn({}, "x-scraper")
    import services.mcp_control as mcp_control

    monkeypatch.setattr(
        mcp_control, "filter_enabled_mcp_configs",
        lambda cfgs: {k: v for k, v in cfgs.items() if k != "x-scraper"},
    )
    with pytest.raises(KeyError):
        await _turn(configs, "x-scraper")

    assert rec.entered_in == ["mcp-owner:x-scraper"]
    kept = rec.registry._entries["x-scraper"]
    assert not kept.lent


@pytest.mark.parametrize(
    "env, persist",
    [({"MCP_POOL_PERSIST": "0"}, True), ({"MCP_OWNER_TASKS": "0"}, True), ({}, False)],
)
async def test_flag_off_keeps_per_turn_lifecycle(
    rec: _Recorder, monkeypatch: pytest.MonkeyPatch, env: dict, persist: bool
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    configs = {"x-scraper": _stdio("x-scraper")}
    await _turn(configs, "x-scraper", persist=persist)
    await _turn(configs, "x-scraper", persist=persist)

    assert len(rec.entered_in) == 2
    assert len(rec.exited_in) == 2
    assert _kept(rec) == set()


async def test_memory_pressure_skips_keeping(
    rec: _Recorder, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(mcp_client, "_memory_use", lambda: (0.9, "anon"))
    with caplog.at_level(logging.INFO, logger=mcp_client.log.name):
        await _turn({"x-scraper": _stdio("x-scraper")}, "x-scraper")

    assert rec.exited_in == ["mcp-owner:x-scraper"]
    assert _kept(rec) == set()
    assert "memory anon at 90% of memory.high (limit 75%)" in caplog.text


async def test_memory_pressure_closes_idle_kept_stdio(
    rec: _Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    configs = {
        "x-scraper": _stdio("x-scraper"), "yfj-quote": _stdio("yfj-quote"),
        "brave-search": _http("brave"),
    }
    for name in configs:
        await _turn(configs, name)
    assert _kept(rec) == set(configs)

    monkeypatch.setattr(mcp_client, "_memory_use", lambda: (0.8, "anon"))
    async with AsyncExitStack() as stack:
        pool = McpPool(stack=stack, available_configs=configs, persist=True)
        await pool.call_tool("mcp__x-scraper__search_x", {"text": "a"})
        # Borrowing x-scraper re-checked memory: idle yfj-quote is closing.
        await _until(lambda: "mcp-owner:yfj-quote" in rec.exited_in)
        assert _kept(rec) == {"x-scraper", "brave-search"}

    await _until(lambda: len(rec.exited_in) == 2)
    assert _kept(rec) == {"brave-search"}  # HTTP holds no process
    assert len(rec.entered_in) == 3

    # Given back without pressure: kept; then pressure on the next give-back.
    monkeypatch.setattr(mcp_client, "_memory_use", lambda: (0.5, "anon"))
    await _turn(configs, "yfj-quote")
    assert _kept(rec) == {"yfj-quote", "brave-search"}
    kept = rec.registry._entries["yfj-quote"]
    entry_after = rec.registry.borrow("yfj-quote", kept.fingerprint)
    assert entry_after is kept
    monkeypatch.setattr(mcp_client, "_memory_use", lambda: (0.8, "current"))
    rec.registry.give_back(kept, used=True, keep=True, reason="test")
    assert _kept(rec) == {"brave-search"}


async def test_memory_log_is_rate_limited(
    rec: _Recorder, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(mcp_client, "_memory_use", lambda: (0.9, "anon"))
    with caplog.at_level(logging.INFO, logger=mcp_client.log.name):
        assert all(mcp_client._memory_blocks_keeping("x") for _ in range(3))
        lines = [r.getMessage() for r in caplog.records if "memory.high" in r.getMessage()]
        assert len(lines) == 1
        assert lines[0].endswith("; x (0 similar lines skipped since the last one)")

        mcp_client._memory_log.last = time.monotonic() - 61  # a minute later
        assert mcp_client._memory_blocks_keeping("y")
    lines = [r.getMessage() for r in caplog.records if "memory.high" in r.getMessage()]
    assert len(lines) == 2
    assert lines[1].endswith("; y (2 similar lines skipped since the last one)")


def test_memory_use_reads_cgroup_v2(tmp_path) -> None:
    proc = tmp_path / "cgroup"
    group = tmp_path / "fs" / "svc"
    group.mkdir(parents=True)
    proc.write_text("0::/svc\n", encoding="utf-8")
    root = str(tmp_path / "fs")

    def use():
        return mcp_client._memory_use(str(proc), root)

    (group / "memory.high").write_text("100\n", encoding="utf-8")
    (group / "memory.current").write_text("90\n", encoding="utf-8")
    (group / "memory.stat").write_text("anon_thp 0\nanon 40\nfile 50\n", encoding="utf-8")
    assert use() == (0.4, "anon")  # page cache is not counted
    (group / "memory.stat").write_text("file 50\n", encoding="utf-8")
    assert use() == (0.9, "current")  # no anon line: memory.current
    (group / "memory.stat").unlink()
    assert use() == (0.9, "current")
    (group / "memory.high").write_text("max\n", encoding="utf-8")
    assert use() is None
    proc.write_text("1:memory:/svc\n", encoding="utf-8")  # cgroup v1
    assert use() is None
    assert mcp_client._memory_use(str(tmp_path / "missing"), root) is None


async def test_concurrent_turns_do_not_share_a_kept_server(rec: _Recorder) -> None:
    configs = {"x-scraper": _stdio("x-scraper")}
    await _turn(configs, "x-scraper")
    hold = asyncio.Event()
    borrowed = asyncio.Event()

    async def holding_turn() -> None:
        async with AsyncExitStack() as stack:
            pool = McpPool(stack=stack, available_configs=configs, persist=True)
            await pool.call_tool("mcp__x-scraper__search_x", {"text": "a"})
            borrowed.set()
            await hold.wait()

    first = asyncio.create_task(holding_turn())
    await borrowed.wait()
    await _turn(configs, "x-scraper")  # the kept one is lent out: spawn fresh
    hold.set()
    await first

    assert len(rec.entered_in) == 2
    assert rec.exited_in == ["mcp-owner:x-scraper"]
    assert _kept(rec) == {"x-scraper"}


async def test_call_with_tools_builds_a_persistent_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built: list[dict] = []

    class _Stop(Exception):
        pass

    def fake_pool(**kwargs):
        built.append(kwargs)
        raise _Stop

    monkeypatch.setattr(entry, "McpPool", fake_pool)
    with pytest.raises(_Stop):
        await entry.call_with_tools("hi", 111, {}, restricted=True)
    assert len(built) == 1
    assert built[0]["persist"] is True


async def test_server_limiter_does_not_touch_pool_state(
    rec: _Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    slot = asyncio.Semaphore(1)
    monkeypatch.setattr(entry, "mcp_server_limiter", lambda: (lambda _name: slot))
    monkeypatch.setattr(tool_concurrency, "TOOL_CALL_TIMEOUT_S", 0.3)
    configs = {"x-scraper": _stdio("x-scraper")}
    async with AsyncExitStack() as stack:
        pool = McpPool(stack=stack, available_configs=configs, persist=True)
        execute = entry._make_execute_tool(
            pool, None, channel_id=111, user_id=222, restricted=True,
        )
        await slot.acquire()  # another call holds the only slot
        with pytest.raises(McpToolNotRun):
            await execute("mcp__x-scraper__search_x", {"text": "queued"})
        assert (pool.handles, pool._called, pool._retired) == ({}, set(), set())
        assert rec.entered_in == []

        slot.release()
        monkeypatch.setattr(tool_concurrency, "TOOL_CALL_TIMEOUT_S", 30)
        assert await execute("mcp__x-scraper__search_x", {"text": "ran"}) == "ran"
        assert (pool._called, pool._retired) == ({"x-scraper"}, set())

    assert _kept(rec) == {"x-scraper"}
    assert slot._value == 1
