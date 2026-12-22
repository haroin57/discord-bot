"""Kept MCP servers across turns (issue #151 B4).

Transports are replaced by in-memory streams with a real FastMCP server
behind them, so the real ``_spawn_one`` and ``ClientSession`` run in the
owner tasks. No subprocess is used; a fake process object stands in for the
stdio child so that "the child exited" can be simulated.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import AsyncExitStack, asynccontextmanager

import anyio
import pytest
from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_client_server_memory_streams

from bot_pipeline.runtime import RuntimeResources
from services.claude_api import mcp_client
from services.claude_api.mcp_client import McpPool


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


def _task_name() -> str:
    task = asyncio.current_task()
    assert task is not None
    return task.get_name()


def _fake_server(rec: _Recorder):
    server = FastMCP("fake")

    @server.tool()
    def echo(text: str) -> str:
        rec.calls += 1
        return text

    @server.tool()
    async def slow(seconds: float) -> str:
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
    monkeypatch.setattr(mcp_client, "_kept_task_registrar", None)
    monkeypatch.setattr(mcp_client, "_memory_pressure", lambda: None)
    for name in (
        "MCP_OWNER_TASKS", "MCP_LAZY_STATIC_SPAWN", "MCP_POOL_PERSIST",
        "MCP_POOL_PERSIST_KEYS", "MCP_POOL_IDLE_TTL_S", "MCP_POOL_MAX_STDIO",
    ):
        monkeypatch.delenv(name, raising=False)
    yield recorder
    await recorder.registry.close_all()


def _stdio(name: str, **extra) -> dict:
    return {"command": name, "startup_timeout": 5, **extra}


def _http(url: str) -> dict:
    return {"type": "http", "url": url, "startup_timeout": 5}


async def _turn(configs: dict, *servers: str, persist: bool = True) -> list[str]:
    async with AsyncExitStack() as stack:
        pool = McpPool(stack=stack, available_configs=configs, persist=persist)
        return [
            await pool.call_tool(f"mcp__{server}__echo", {"text": server})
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


async def test_http_server_kept_without_allowlist_or_stdio_slot(
    rec: _Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCP_POOL_PERSIST_KEYS", "")
    monkeypatch.setenv("MCP_POOL_MAX_STDIO", "0")
    configs = {"brave-search": _http("brave"), "x-scraper": _stdio("x-scraper")}
    await _turn(configs, "brave-search", "x-scraper")
    await _turn(configs, "brave-search")

    assert rec.entered_in == ["mcp-owner:brave-search", "mcp-owner:x-scraper"]
    assert rec.exited_in == ["mcp-owner:x-scraper"]
    assert _kept(rec) == {"brave-search"}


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
    monkeypatch.setenv(
        "MCP_POOL_PERSIST_KEYS", "mem0,playwright,realestate,nature-remo,yfj-quote",
    )
    configs = {
        "mem0": _stdio("mem0"),
        "playwright": _stdio("playwright"),
        "realestate": _stdio("realestate"),
        "nature-remo": _stdio("nature-remo"),
        "kanae-alarm": _http("alarm"),
        "agentic-inbox": _http("inbox"),
        "yfj-quote": _stdio("yfj-quote", env={"OBS_SPEAKER_USER_ID": "111"}),
    }
    await _turn(configs, *configs)

    assert len(rec.exited_in) == len(configs)
    assert _kept(rec) == set()


def test_user_gated_servers_are_in_the_never_list() -> None:
    from services.claude_api.tool_catalog import _GATED_SERVERS

    assert set(_GATED_SERVERS) <= mcp_client._NEVER_PERSIST_KEYS
    assert {"mem0", "playwright"} <= mcp_client._NEVER_PERSIST_KEYS


@pytest.mark.parametrize("how", ["timeout", "cancel"])
async def test_cancelled_or_timed_out_call_is_not_kept(
    rec: _Recorder, how: str
) -> None:
    async with AsyncExitStack() as stack:
        pool = McpPool(
            stack=stack, available_configs={"x-scraper": _stdio("x-scraper")},
            persist=True,
        )
        call = pool.call_tool("mcp__x-scraper__slow", {"seconds": 30})
        if how == "timeout":
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(call, 0.2)
        else:
            task = asyncio.create_task(call)
            await asyncio.sleep(0.2)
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
        assert await pool.call_tool("mcp__x-scraper__echo", {"text": "a"}) == "a"

        async def broken(*_args, **_kwargs):
            raise anyio.ClosedResourceError

        pool.handles["x-scraper"].session.call_tool = broken
        with pytest.raises(anyio.ClosedResourceError):
            await pool.call_tool("mcp__x-scraper__echo", {"text": "b"})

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


async def test_shutdown_closes_kept_servers_in_their_owner_tasks(
    rec: _Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_browser() -> None:
        return None

    resources = RuntimeResources(background_tasks=set(), close_browser=no_browser)
    monkeypatch.setattr(mcp_client, "_kept_task_registrar", resources.register_task)
    configs = {"x-scraper": _stdio("x-scraper"), "brave-search": _http("brave")}
    await _turn(configs, "x-scraper", "brave-search")
    assert _kept(rec) == {"x-scraper", "brave-search"}

    await resources.close()

    assert sorted(rec.exited_in) == ["mcp-owner:brave-search", "mcp-owner:x-scraper"]
    assert _kept(rec) == set()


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
    rec: _Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcp_client, "_memory_pressure", lambda: True)
    await _turn({"x-scraper": _stdio("x-scraper")}, "x-scraper")

    assert rec.exited_in == ["mcp-owner:x-scraper"]
    assert _kept(rec) == set()


def test_memory_pressure_reads_cgroup_v2(tmp_path) -> None:
    proc = tmp_path / "cgroup"
    group = tmp_path / "fs" / "svc"
    group.mkdir(parents=True)
    proc.write_text("0::/svc\n", encoding="utf-8")
    root = str(tmp_path / "fs")

    (group / "memory.high").write_text("100\n", encoding="utf-8")
    (group / "memory.current").write_text("80\n", encoding="utf-8")
    assert mcp_client._memory_pressure(str(proc), root) is True
    (group / "memory.current").write_text("50\n", encoding="utf-8")
    assert mcp_client._memory_pressure(str(proc), root) is False
    (group / "memory.high").write_text("max\n", encoding="utf-8")
    assert mcp_client._memory_pressure(str(proc), root) is None
    proc.write_text("1:memory:/svc\n", encoding="utf-8")  # cgroup v1
    assert mcp_client._memory_pressure(str(proc), root) is None
    assert mcp_client._memory_pressure(str(tmp_path / "missing"), root) is None


async def test_concurrent_turns_do_not_share_a_kept_server(rec: _Recorder) -> None:
    configs = {"x-scraper": _stdio("x-scraper")}
    await _turn(configs, "x-scraper")
    hold = asyncio.Event()
    borrowed = asyncio.Event()

    async def holding_turn() -> None:
        async with AsyncExitStack() as stack:
            pool = McpPool(stack=stack, available_configs=configs, persist=True)
            await pool.call_tool("mcp__x-scraper__echo", {"text": "a"})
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
