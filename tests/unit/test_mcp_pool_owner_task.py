"""McpPool owner tasks (issue #151 A2): task affinity of MCP sessions.

The transport is replaced by an in-memory pair of streams with a real FastMCP
server behind it, so the real ``_spawn_one`` enters a real ``ClientSession``
(and the transport's own AnyIO task group). Exiting either from a task other
than the one that entered it raises ``RuntimeError``. No subprocess is used.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import AsyncExitStack, asynccontextmanager

import anyio
import pytest
from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_client_server_memory_streams

from services.claude_api import mcp_client
from services.claude_api.mcp_client import McpPool


class _Recorder:
    def __init__(self) -> None:
        self.entered_in: list[str] = []
        self.exited_in: list[str] = []
        self.started = asyncio.Event()
        self.gate: asyncio.Event | None = None  # transport waits before starting
        self.server_gate: asyncio.Event | None = None  # server waits before serving
        self.fail: Exception | None = None
        self.fail_names: set[str] = set()
        self.name_gates: dict[str, asyncio.Event] = {}  # per server, before starting
        self.crash: asyncio.Event | None = None  # transport fails after ready
        self.serving = asyncio.Event()  # the server side is up (or at its gate)
        self.tool_started = asyncio.Event()  # a slow call reached the server


def _task_name() -> str:
    task = asyncio.current_task()
    assert task is not None
    return task.get_name()


def _fake_server(rec: _Recorder):
    server = FastMCP("fake")

    @server.tool()
    def echo(text: str) -> str:
        return text

    @server.tool()
    async def slow(seconds: float) -> str:
        rec.tool_started.set()
        await anyio.sleep(seconds)
        return "done"

    return server._mcp_server


async def _until(condition, timeout: float = 10.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not condition():
        assert asyncio.get_running_loop().time() < deadline, "condition not reached"
        await asyncio.sleep(0.01)


@pytest.fixture
def rec(monkeypatch: pytest.MonkeyPatch) -> _Recorder:
    recorder = _Recorder()

    @asynccontextmanager
    async def memory_transport(argv, *, env, cwd, deadline, process_observer=None):
        recorder.entered_in.append(_task_name())
        recorder.started.set()
        if recorder.gate is not None:
            await recorder.gate.wait()
        if recorder.fail is not None:
            raise recorder.fail
        if argv[0] in recorder.fail_names:
            raise RuntimeError("cannot start")
        if argv[0] in recorder.name_gates:
            await recorder.name_gates[argv[0]].wait()
        server = _fake_server(recorder)

        async def serve(read, write) -> None:
            recorder.serving.set()
            if recorder.server_gate is not None:
                await recorder.server_gate.wait()
            await server.run(read, write, server.create_initialization_options())

        async def crash_later() -> None:
            assert recorder.crash is not None
            await recorder.crash.wait()
            raise RuntimeError("transport crashed")

        async with create_client_server_memory_streams() as (client, served):
            async with anyio.create_task_group() as tg:
                tg.start_soon(serve, served[0], served[1])
                if recorder.crash is not None:
                    tg.start_soon(crash_later)
                try:
                    yield client
                finally:
                    recorder.exited_in.append(_task_name())
                    tg.cancel_scope.cancel()

    monkeypatch.setattr(mcp_client, "managed_stdio_client", memory_transport)
    monkeypatch.delenv("MCP_OWNER_TASKS", raising=False)
    monkeypatch.delenv("MCP_LAZY_STATIC_SPAWN", raising=False)
    return recorder


def _configs(*names: str) -> dict[str, dict]:
    return {name: {"command": name, "startup_timeout": 5} for name in names}


def _live_owner_tasks() -> list[asyncio.Task]:
    return [
        task for task in asyncio.all_tasks()
        if task.get_name().startswith("mcp-owner:") and not task.done()
    ]


async def test_spawn_in_gather_child_and_close_from_parent(rec: _Recorder) -> None:
    async with AsyncExitStack() as stack:
        pool = McpPool(stack=stack, available_configs=_configs("srv"))
        (handle,) = await asyncio.gather(pool.ensure_spawned("srv"))
        assert [tool.name for tool in handle.tools] == ["echo", "slow"]
        assert await pool.call_tool("mcp__srv__echo", {"text": "hi"}) == "hi"

    assert rec.entered_in == ["mcp-owner:srv"]
    assert rec.exited_in == ["mcp-owner:srv"]
    assert _live_owner_tasks() == []


async def test_parallel_calls_share_one_spawn(rec: _Recorder) -> None:
    async with AsyncExitStack() as stack:
        pool = McpPool(stack=stack, available_configs=_configs("srv"))
        results = await asyncio.gather(*(
            pool.call_tool("mcp__srv__echo", {"text": str(i)}) for i in range(4)
        ))
        handles = await asyncio.gather(*(pool.ensure_spawned("srv") for _ in range(3)))

    assert results == ["0", "1", "2", "3"]
    assert len({id(h) for h in handles}) == 1
    assert rec.entered_in == ["mcp-owner:srv"]
    assert rec.exited_in == ["mcp-owner:srv"]


async def test_turn_cancelled_during_spawn_leaks_nothing(rec: _Recorder) -> None:
    rec.server_gate = asyncio.Event()  # initialize() never gets an answer

    async def turn() -> None:
        async with AsyncExitStack() as stack:
            pool = McpPool(stack=stack, available_configs=_configs("srv"))
            await pool.ensure_spawned("srv")

    task = asyncio.create_task(turn())
    await rec.serving.wait()  # transport up, initialize() pending at the gate
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # The partial transport and session unwound inside the owner task.
    assert rec.exited_in == ["mcp-owner:srv"]
    assert _live_owner_tasks() == []


async def test_waiter_cancel_does_not_cancel_shared_spawn(rec: _Recorder) -> None:
    rec.gate = asyncio.Event()
    async with AsyncExitStack() as stack:
        pool = McpPool(stack=stack, available_configs=_configs("srv"))
        first = asyncio.create_task(pool.ensure_spawned("srv"))
        await rec.started.wait()
        second = asyncio.create_task(pool.ensure_spawned("srv"))
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        rec.gate.set()
        handle = await second
        assert handle is pool.handles["srv"]
    assert rec.entered_in == ["mcp-owner:srv"]


async def test_startup_failure_reaches_every_waiter(rec: _Recorder) -> None:
    rec.gate = asyncio.Event()
    rec.fail = RuntimeError("boom")
    async with AsyncExitStack() as stack:
        pool = McpPool(stack=stack, available_configs=_configs("srv"))
        waiters = [asyncio.create_task(pool.ensure_spawned("srv")) for _ in range(3)]
        await rec.started.wait()
        rec.gate.set()
        results = await asyncio.gather(*waiters, return_exceptions=True)
        # Reported as a server that did not start, with the cause attached.
        assert all(
            isinstance(r, RuntimeError)
            and str(r) == "MCP server 'srv' failed to start (RuntimeError)"
            and str(r.__cause__) == "boom"
            for r in results
        )
        assert rec.entered_in == ["mcp-owner:srv"]
        assert "srv" not in pool.handles

        # As with the inline path, a later call retries the spawn.
        rec.fail = None
        assert await pool.call_tool("mcp__srv__echo", {"text": "ok"}) == "ok"
    assert rec.entered_in == ["mcp-owner:srv", "mcp-owner:srv"]
    assert _live_owner_tasks() == []


async def test_spawn_eager_is_concurrent_and_keeps_handle_order(rec: _Recorder) -> None:
    rec.name_gates = {"slow": asyncio.Event()}
    rec.fail_names = {"bad"}
    async with AsyncExitStack() as stack:
        pool = McpPool(stack=stack, available_configs=_configs("slow", "bad", "fast"))
        warmup = asyncio.create_task(pool.spawn_eager(["slow", "bad", "fast"]))
        # fast is ready while slow is still held: they did not run in turn.
        await _until(lambda: "fast" in pool.handles)
        rec.name_gates["slow"].set()
        await warmup
        # Completion order was fast, slow; the advertised order stays the
        # order a sequential warmup gives.
        assert list(pool.handles) == ["slow", "fast"]
    assert _live_owner_tasks() == []


async def test_spawn_log_label(rec: _Recorder, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="services.claude_api.mcp_client")
    async with AsyncExitStack() as stack:
        pool = McpPool(stack=stack, available_configs=_configs("warm", "cold"))
        await pool.spawn_eager(["warm"])
        await pool.call_tool("mcp__cold__echo", {"text": "x"})
    messages = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("MCP spawned (eager): warm (2 tools) in ") for m in messages)
    assert any(m.startswith("MCP spawned (lazy): cold (2 tools) in ") for m in messages)


async def test_flag_off_spawns_inline_in_caller_task(
    rec: _Recorder,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("MCP_OWNER_TASKS", "0")
    caplog.set_level(logging.INFO, logger="services.claude_api.mcp_client")
    async with AsyncExitStack() as stack:
        pool = McpPool(stack=stack, available_configs=_configs("a", "b"))
        await pool.spawn_eager(["a", "b"])
        assert _live_owner_tasks() == []
        assert await pool.call_tool("mcp__a__echo", {"text": "x"}) == "x"
    caller = _task_name()
    assert rec.entered_in == [caller, caller]
    assert rec.exited_in == [caller, caller]
    assert any(
        r.getMessage().startswith("MCP spawned (eager): a (2 tools) in ")
        for r in caplog.records
    )


async def test_closed_pool_refuses_new_spawn(rec: _Recorder) -> None:
    async with AsyncExitStack() as stack:
        pool = McpPool(stack=stack, available_configs=_configs("a", "b"))
        await pool.ensure_spawned("a")
    with pytest.raises(RuntimeError, match="closing"):
        await pool.ensure_spawned("b")
    assert _live_owner_tasks() == []


async def test_stale_static_schema_tool_is_a_tool_error(
    rec: _Recorder, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with AsyncExitStack() as stack:
        pool = McpPool(stack=stack, available_configs=_configs("srv"))
        with pytest.raises(LookupError, match="no tool 'gone'"):
            await pool.call_tool("mcp__srv__gone", {})
        # Kill switch off: the call reaches the server, as before.
        monkeypatch.setenv("MCP_LAZY_STATIC_SPAWN", "0")
        out = await pool.call_tool("mcp__srv__gone", {})
        assert isinstance(out, str) and "gone" in out


async def test_startup_timeout_names_the_server_not_the_tool(rec: _Recorder) -> None:
    rec.server_gate = asyncio.Event()  # initialize() never gets an answer
    configs = {"srv": {"command": "srv", "startup_timeout": 0.2,
                       "env": {"SOME_TOKEN": "not-in-the-message"}}}
    async with AsyncExitStack() as stack:
        pool = McpPool(stack=stack, available_configs=configs)
        with pytest.raises(RuntimeError) as raised:
            await pool.call_tool("mcp__srv__echo", {"text": "x"})
    assert str(raised.value) == "MCP server 'srv' failed to start (TimeoutError)"
    assert isinstance(raised.value.__cause__, TimeoutError)
    assert "not-in-the-message" not in str(raised.value)
    assert _live_owner_tasks() == []


async def test_cancel_during_tool_call(rec: _Recorder) -> None:
    async with AsyncExitStack() as stack:
        pool = McpPool(stack=stack, available_configs=_configs("srv"))
        call = asyncio.create_task(
            pool.call_tool("mcp__srv__slow", {"seconds": 30})
        )
        await rec.tool_started.wait()  # the call is in flight on the server
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        assert _live_owner_tasks() != []  # the server outlives the call
    assert rec.exited_in == ["mcp-owner:srv"]
    assert _live_owner_tasks() == []


async def test_owner_that_dies_after_ready_is_not_reused(rec: _Recorder) -> None:
    rec.crash = asyncio.Event()
    async with AsyncExitStack() as stack:
        pool = McpPool(stack=stack, available_configs=_configs("srv"))
        assert await pool.call_tool("mcp__srv__echo", {"text": "a"}) == "a"
        first = pool._owners["srv"]
        rec.crash.set()
        await asyncio.wait({first.task}, timeout=3)
        assert first.task.done()

        rec.crash = None
        assert await pool.call_tool("mcp__srv__echo", {"text": "b"}) == "b"
        assert pool._owners["srv"] is not first
    assert rec.entered_in == ["mcp-owner:srv", "mcp-owner:srv"]
    assert _live_owner_tasks() == []


async def test_parallel_first_calls_share_one_spawn(rec: _Recorder) -> None:
    rec.gate = asyncio.Event()
    async with AsyncExitStack() as stack:
        pool = McpPool(stack=stack, available_configs=_configs("srv"))
        spawn = pool.ensure_spawned
        entered: list[str] = []
        both_waiting = asyncio.Event()

        async def counting_spawn(name: str, **kwargs):
            entered.append(name)
            if len(entered) == 2:
                both_waiting.set()
            return await spawn(name, **kwargs)

        pool.ensure_spawned = counting_spawn  # type: ignore[method-assign]
        pair = asyncio.gather(
            pool.call_tool("mcp__srv__echo", {"text": "1"}),
            pool.call_tool("mcp__srv__echo", {"text": "2"}),
        )
        # Both calls are inside ensure_spawned while the transport is held.
        await both_waiting.wait()
        await rec.started.wait()
        rec.gate.set()
        assert await pair == ["1", "2"]
    assert rec.entered_in == ["mcp-owner:srv"]
    assert rec.exited_in == ["mcp-owner:srv"]
