"""#149: memory growth of the shared Mem0 daemons.

* ``assoc.IndexCache`` rebuilds stale indexes on ONE long-lived daemon thread
  instead of a fresh thread per rebuild (each fresh thread could get its own
  glibc malloc arena and leave the previous index behind as fragmentation).
* ``mcp_mem0_server``'s shared HTTP runtime: a capped default executor, a
  periodic ``malloc_trim(0)``, stateless streamable HTTP and the hook socket
  served from the same process -- all opt-in through env; unset env changes
  nothing.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import socket
import stat
import tempfile
import threading
import time
from pathlib import Path

import pytest

import mcp_mem0_server as srv
from services.mem0 import assoc

RUNTIME_ENV = (
    "MCP_STATELESS_HTTP",
    "MEM0_DEFAULT_EXECUTOR_WORKERS",
    "MEM0_MALLOC_TRIM_INTERVAL_S",
    "MEM0_HOOK_SOCKET",
)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _wait(predicate, what: str, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(f"timed out waiting for {what}")


# ---------------------------------------------------------------------------
# IndexCache: one refresh thread
# ---------------------------------------------------------------------------

class TestIndexRefreshWorker:
    def test_background_rebuilds_share_one_daemon_thread(self):
        clock = Clock()
        cache = assoc.IndexCache(clock=clock)
        threads: list[threading.Thread] = []

        def build():
            threads.append(threading.current_thread())
            return object()

        first = cache.get_or_refresh("u", build, ttl_s=10)
        assert threads == [threading.current_thread()]  # cold build: caller's thread
        for round_ in (1, 2, 3):
            stale = cache.peek("u")
            clock.now += 11
            assert cache.get_or_refresh("u", build, ttl_s=10) is stale  # served at once
            _wait(lambda: cache.peek("u") is not stale, f"refresh {round_}")
        assert first is not cache.peek("u")
        refreshers = threads[1:]
        assert len(refreshers) == 3
        assert len({t.ident for t in refreshers}) == 1, "every rebuild must run on the same thread"
        assert refreshers[0].name == "assoc-index-refresh" and refreshers[0].daemon

    def test_a_running_rebuild_is_not_queued_twice(self):
        clock = Clock()
        cache = assoc.IndexCache(clock=clock)
        release = threading.Event()
        calls = []

        def slow_build():
            calls.append(1)
            if len(calls) > 1:
                release.wait(5)
            return object()

        cache.get_or_refresh("u", slow_build, ttl_s=10)
        stale = cache.peek("u")
        clock.now += 11
        for _ in range(5):
            assert cache.get_or_refresh("u", slow_build, ttl_s=10) is stale
        _wait(lambda: len(calls) == 2, "the one rebuild to start")
        release.set()
        _wait(lambda: cache.peek("u") is not stale, "the rebuild to land")
        assert len(calls) == 2

    def test_a_failed_rebuild_keeps_the_stale_index_and_the_worker(self):
        clock = Clock()
        cache = assoc.IndexCache(clock=clock)
        good = object()
        attempts = []

        def flaky():
            attempts.append(threading.current_thread().ident)
            if len(attempts) == 2:
                raise RuntimeError("store down")
            return good if len(attempts) == 1 else object()

        cache.get_or_refresh("u", flaky, ttl_s=10)
        clock.now += 11
        assert cache.get_or_refresh("u", flaky, ttl_s=10, retry_after_s=5) is good
        _wait(lambda: len(attempts) == 2, "the failing rebuild")
        _wait(lambda: "u" not in cache._refreshing, "the failure to be recorded")
        assert cache.peek("u") is good
        clock.now += 6  # past retry_after_s
        assert cache.get_or_refresh("u", flaky, ttl_s=10, retry_after_s=5) is good
        _wait(lambda: cache.peek("u") is not good, "the retry")
        assert attempts[1] == attempts[2], "the worker survived the failed job"

    def test_worker_restarts_if_its_thread_is_gone(self, monkeypatch):
        worker = assoc._RefreshWorker(name="assoc-index-refresh-test")
        done = threading.Event()
        worker.submit(done.set)
        assert done.wait(5)
        dead = threading.Thread(target=lambda: None)
        dead.start()
        dead.join()
        monkeypatch.setattr(worker, "_thread", dead)
        again = threading.Event()
        worker.submit(again.set)
        assert again.wait(5)
        assert worker._thread is not dead and worker._thread.is_alive()


# ---------------------------------------------------------------------------
# mcp_mem0_server shared HTTP runtime
# ---------------------------------------------------------------------------

@pytest.fixture
def runtime_env(monkeypatch):
    for name in RUNTIME_ENV:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


@pytest.fixture
def sock_dir():
    path = Path(tempfile.mkdtemp(prefix="m0rt-"))  # short: AF_UNIX paths are capped at 108 bytes
    yield path
    shutil.rmtree(path, ignore_errors=True)


async def ask(path: str, payload: bytes, timeout: float = 5.0) -> bytes:
    reader, writer = await asyncio.open_unix_connection(path)
    writer.write(payload)
    await writer.drain()
    writer.write_eof()
    data = await asyncio.wait_for(reader.read(), timeout=timeout)
    writer.close()
    return data


def _thread_name() -> str:
    return threading.current_thread().name


class TestSharedHttpRuntime:
    async def test_unset_env_changes_nothing(self, runtime_env, sock_dir):
        before = {t.get_name() for t in asyncio.all_tasks()}
        async with srv._shared_http_runtime():
            name = await asyncio.get_running_loop().run_in_executor(None, _thread_name)
            assert not name.startswith("mem0-io")
            assert {t.get_name() for t in asyncio.all_tasks()} - before == set()
        assert list(sock_dir.iterdir()) == []

    async def test_env_enables_executor_trim_and_hook(self, runtime_env, sock_dir):
        trims: list[int] = []
        runtime_env.setattr(srv, "_malloc_trim_function", lambda: trims.append)
        seen = {}

        async def fake_search(query, user_id, **kwargs):
            seen.update(query=query, user_id=user_id, **kwargs)
            return [{"id": "m1", "memory": "先輩は #149 のテスト用シンセを使っている", "metadata": {}}]

        import services.mem0.search as search_mod
        runtime_env.setattr(search_mod, "search_memories_smart", fake_search)
        hook = str(sock_dir / "hook.sock")
        runtime_env.setenv("MEM0_DEFAULT_EXECUTOR_WORKERS", "2")
        runtime_env.setenv("MEM0_MALLOC_TRIM_INTERVAL_S", "0.05")
        runtime_env.setenv("MEM0_HOOK_SOCKET", hook)

        async with srv._shared_http_runtime():
            name = await asyncio.get_running_loop().run_in_executor(None, _thread_name)
            assert name.startswith("mem0-io")
            assert oct(stat.S_IMODE(os.stat(hook).st_mode)) == "0o600"
            block = (await ask(hook, "シンセって何\n".encode())).decode()
            assert "#149 のテスト用シンセ" in block
            assert seen == {"query": "シンセって何", "user_id": srv.DEFAULT_USER_ID, "limit": 4,
                            "rewrite": False, "rerank": False, "include_core": True}
            for _ in range(100):
                if trims:
                    break
                await asyncio.sleep(0.02)
            assert trims and trims[0] == 0
        assert not os.path.exists(hook), "the socket is removed on shutdown"
        assert "mem0-malloc-trim" not in {t.get_name() for t in asyncio.all_tasks()}

    async def test_hook_survives_empty_garbage_errors_and_slow_clients(self, runtime_env, sock_dir):
        async def broken_search(*args, **kwargs):
            raise RuntimeError("store down")

        import services.mem0.search as search_mod
        runtime_env.setattr(search_mod, "search_memories_smart", broken_search)
        runtime_env.setattr(srv, "_HOOK_READ_TIMEOUT_S", 0.2)
        hook = str(sock_dir / "hook.sock")
        runtime_env.setenv("MEM0_HOOK_SOCKET", hook)
        async with srv._shared_http_runtime():
            assert await ask(hook, b"\n") == b""
            assert await ask(hook, b"") == b""
            assert await ask(hook, b"\xff\xfe broken utf8\n") == b""  # search error -> empty
            reader, writer = await asyncio.open_unix_connection(hook)  # never sends a line
            assert await asyncio.wait_for(reader.read(), timeout=5) == b""
            writer.close()
            assert await ask(hook, b"\n") == b"", "still serving after a slow client"

    async def test_stale_socket_file_is_replaced(self, runtime_env, sock_dir):
        hook = str(sock_dir / "hook.sock")
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale.bind(hook)
        stale.close()  # a dead daemon's leftover
        runtime_env.setenv("MEM0_HOOK_SOCKET", hook)
        async with srv._shared_http_runtime():
            assert await ask(hook, b"\n") == b""

    def test_malloc_trim_function_is_glibc_or_none(self):
        trim = srv._malloc_trim_function()
        if trim is not None:
            assert trim(0) in (0, 1)


class TestSharedHttpApp:
    def test_stateless_flag_and_lifespan_wrap(self, runtime_env):
        runtime_env.setattr(srv.mcp.settings, "stateless_http", False)
        runtime_env.setattr(srv.mcp, "_session_manager", None)
        runtime_env.setenv("MCP_STATELESS_HTTP", "1")
        app = srv._shared_http_app()
        assert srv.mcp.settings.stateless_http is True
        assert srv.mcp.session_manager.stateless is True
        assert app.router.lifespan_context.__qualname__.endswith("_shared_http_app.<locals>.lifespan")

    def test_default_keeps_sessions(self, runtime_env):
        runtime_env.setattr(srv.mcp.settings, "stateless_http", False)
        runtime_env.setattr(srv.mcp, "_session_manager", None)
        srv._shared_http_app()
        assert srv.mcp.session_manager.stateless is False
