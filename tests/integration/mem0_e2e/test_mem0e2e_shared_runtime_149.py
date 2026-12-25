"""#149: ``mcp_mem0_server.py`` as the ONE shared Mem0 daemon.

The server runs as a real streamable-HTTP subprocess with the env the
``mcp-mem0-shared`` unit gets after #149: stateless HTTP, a capped default
executor, periodic ``malloc_trim`` and the UserPromptSubmit hook socket served
from the same process (so ``mem0-hook-daemon`` is no longer needed). The other
modules of this lane run the same entry point with none of that env, which
covers "unset env keeps the old behaviour".
"""

from __future__ import annotations

import os
import shutil
import socket
import stat
import tempfile
import uuid
from pathlib import Path

import pytest

import _mem0e2e_support as support
from _mem0e2e_mcp import McpHttpServer, RawHttpMcp
from _mem0e2e_support import mark

pytestmark = [pytest.mark.mem0_e2e]

HAROIN = support.HAROIN_ID


@pytest.fixture(scope="module", params=["legacy", "alpha"])
def shared(request, chroma_server, lane_tmp):
    root = lane_tmp / f"rt149-{request.param}-{uuid.uuid4().hex[:6]}"
    env = support.mem0_env(root=root, chroma_port=chroma_server.port,
                           collection=f"e2e_rt149_{uuid.uuid4().hex[:10]}",
                           alpha=request.param == "alpha")
    sock_dir = Path(tempfile.mkdtemp(prefix="m0rt-"))  # AF_UNIX paths are capped at 108 bytes
    hook = str(sock_dir / "hook.sock")
    server = McpHttpServer(
        env, root,
        MCP_STATELESS_HTTP="1",
        MEM0_DEFAULT_EXECUTOR_WORKERS="2",
        MEM0_MALLOC_TRIM_INTERVAL_S="0.5",
        MEM0_HOOK_SOCKET=hook,
    ).start()
    try:
        support.wait_until(lambda: os.path.exists(hook), timeout=30, what="hook socket")
        yield {"server": server, "hook": hook, "path": request.param}
    finally:
        server.stop()
        shutil.rmtree(sock_dir, ignore_errors=True)
        shutil.rmtree(root, ignore_errors=True)


def ask_hook(path: str, query: str, timeout: float = 60.0) -> str:
    """Exactly what mem0_hook_search.py (the Mac hook's client) does."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect(path)
    s.sendall((query + "\n").encode("utf-8"))
    s.shutdown(socket.SHUT_WR)
    chunks = []
    while True:
        data = s.recv(4096)
        if not data:
            break
        chunks.append(data)
    s.close()
    return b"".join(chunks).decode("utf-8", "replace")


def test_runtime_comes_up_with_every_knob(shared):
    log = shared["server"].log()
    assert "shared HTTP runtime: stateless=True executor_workers=2" in log
    assert f"hook_socket={shared['hook']}" in log
    assert oct(stat.S_IMODE(os.stat(shared["hook"]).st_mode)) == "0o600"


def test_one_process_answers_mcp_and_the_hook(shared):
    client = shared["server"].client()
    try:
        value = mark("RT149")
        assert client.call("add", user_message=f"先輩は {value} というシンセを使っています。",
                           assistant_message="了解です", user_id=HAROIN).startswith("stored 1")
        assert value in client.call("search", query=f"{value} のシンセ")
    finally:
        client.close()
    block = ask_hook(shared["hook"], f"{value} のシンセって何")
    assert value in block
    assert ask_hook(shared["hook"], "") == ""
    assert shared["server"].alive(), shared["server"].log()[-3000:]


def test_stateless_http_keeps_no_session_per_client(shared):
    server = shared["server"]
    for _ in range(30):  # clients that never send DELETE (a killed Claude Code)
        raw = RawHttpMcp(server.url)
        try:
            raw.initialize()
            assert raw.session_id is None, "stateless HTTP must not hand out session ids"
            assert "search" in raw.list_tools()
        finally:
            raw.close()
    assert "Created new transport with session ID" not in server.log()
    assert server.alive(), server.log()[-3000:]


def test_hook_socket_is_removed_on_shutdown(chroma_server, lane_tmp):
    root = lane_tmp / f"rt149-stop-{uuid.uuid4().hex[:6]}"
    env = support.mem0_env(root=root, chroma_port=chroma_server.port,
                           collection=f"e2e_rt149s_{uuid.uuid4().hex[:10]}", alpha=False)
    sock_dir = Path(tempfile.mkdtemp(prefix="m0rt-"))
    hook = str(sock_dir / "hook.sock")
    server = McpHttpServer(env, root, MEM0_HOOK_SOCKET=hook).start()
    try:
        support.wait_until(lambda: os.path.exists(hook), timeout=30, what="hook socket")
        assert "shared HTTP runtime: stateless=False executor_workers=default malloc_trim=off" in server.log()
        server.stop()  # SIGTERM -> uvicorn graceful shutdown -> lifespan exit
        assert not os.path.exists(hook)
    finally:
        server.stop()
        shutil.rmtree(sock_dir, ignore_errors=True)
        shutil.rmtree(root, ignore_errors=True)
