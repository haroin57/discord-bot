"""A. ``mcp_mem0_server.py`` over stdio, spawned exactly as the bot does it.

The server config is the bot's own ``config.MCP_SERVERS_MEMORY["mem0"]``
(command, args and env snapshot incl. the #102 allow-list derived from
``ADMIN_USER_IDS``), spawned through ``services.claude_api.mcp_client`` and
spoken to with the official ``mcp`` ``ClientSession``. The only additions to
the env are the lane's ``PYTHONPATH`` (fakes bootstrap + vendored alpha) and
``MEM0_E2E_FAKES=1``, plus ``MEM0_MCP_ADD_ASYNC=0`` for the cases that assert
the synchronous ``stored N`` reply (the bot's default queues ``add`` into the
outbox the bot drains; ADR-0074, covered by the async case below).
"""

from __future__ import annotations

import contextlib
import copy
import os
import shutil
import uuid
from types import SimpleNamespace

import pytest

import _mem0e2e_support as support
from _mem0e2e_support import mark
from conftest import build_world

pytestmark = [pytest.mark.mem0_e2e]

HAROIN = support.HAROIN_ID
B0N = support.B0NCHICHI_ID



@pytest.fixture(scope="module", params=["legacy", "alpha"])
def world(request, chroma_server, lane_tmp):
    """The bot's world, with both real admin snowflakes configured."""
    root = lane_tmp / f"stdio-{uuid.uuid4().hex[:8]}"
    built, teardown = build_world(
        request.param, chroma_server, root,
        extra_env={"ADMIN_USER_IDS": f"{HAROIN},{B0N}"},
    )
    try:
        yield built
    finally:
        teardown()
        shutil.rmtree(root, ignore_errors=True)


@contextlib.asynccontextmanager
async def stdio_server(*, async_add: bool = False):
    """Spawn + session in one task: the session's anyio cancel scope must be
    exited by the task that entered it (see mcp_client._enter_task_affine_session)."""
    from config import MCP_SERVERS_MEMORY
    from services.claude_api.mcp_client import _spawn_one

    cfg = copy.deepcopy(MCP_SERVERS_MEMORY["mem0"])
    cfg["env"].update(
        MEM0_E2E_FAKES="1",
        PYTHONPATH=os.pathsep.join([str(support.BOOT_DIR), str(support.VENDOR_ALPHA)]),
    )
    if not async_add:
        cfg["env"]["MEM0_MCP_ADD_ASYNC"] = "0"
    cfg["startup_timeout"] = 60
    processes = []
    async with contextlib.AsyncExitStack() as stack:
        handle = await _spawn_one(stack, "mem0", cfg, process_observer=processes.append)

        async def call(tool: str, **arguments) -> str:
            result = await handle.session.call_tool(tool, arguments)
            return "".join(getattr(part, "text", "") for part in result.content)

        yield SimpleNamespace(call=call, handle=handle, cfg=cfg, processes=processes)
    for process in processes:
        assert process.returncode is not None, "stdio MCP server was not reaped"


def test_bot_config_derives_the_allow_list_from_admins(world):
    from config import MCP_SERVERS_MEMORY

    env = MCP_SERVERS_MEMORY["mem0"]["env"]
    assert env["MEM0_MCP_ALLOWED_USER_IDS"] == ",".join(sorted([HAROIN, B0N]))
    assert env["CHROMA_PORT"] == str(world.chroma.port), "the spawn env must carry the lane store"
    assert env["MEM0_ALPHA_ENABLED"] == ("1" if world.alpha else "0")


async def test_stdio_lists_tools_and_round_trips(world):
    async with stdio_server() as stdio:
        await _test_stdio_lists_tools_and_round_trips(stdio)


async def _test_stdio_lists_tools_and_round_trips(stdio):
    assert {t.name for t in stdio.handle.tools} >= {"search", "add", "list_all", "delete"}
    value = mark("STDIO")
    assert (await stdio.call("add", user_message=f"先輩は {value} を聴いています。",
                             assistant_message="いいですね")).startswith("stored 1")
    assert value in await stdio.call("search", query=f"{value} を聴いています")


async def test_stdio_async_add_is_stored_by_the_bot_drain(world):
    """Default bot config: ``add`` only queues; the bot's worker stores it (ADR-0074)."""
    from services.mem0 import add_outbox

    outbox = add_outbox.bot_outbox_dir()
    assert outbox == os.path.join(world.env["BOT_STATE_DIR"], "mem0_add_outbox")
    value = mark("ASYNC")
    query = f"{value} を聴いています"
    async with stdio_server(async_add=True) as stdio:
        reply = await stdio.call("add", user_message=f"先輩は {value} を聴いています。",
                                 assistant_message="いいですね")
        assert reply.startswith("queued for background extraction (job="), reply
        assert add_outbox.pending_count(outbox) == 1
        assert value not in (await stdio.call("search", query=query)).split("(no memories found")[0]

        drained = 0
        while await add_outbox.drain_once(outbox, world.mem0.add_memories):
            drained += 1
        assert drained == 1
        assert add_outbox.pending_count(outbox) == 0
        assert not os.path.isdir(os.path.join(outbox, add_outbox.DEAD_DIR))
        assert value in await stdio.call("search", query=query)


async def test_stdio_serves_both_admins_without_cross_talk(world):
    async with stdio_server() as stdio:
        await _test_stdio_serves_both_admins_without_cross_talk(stdio)


async def _test_stdio_serves_both_admins_without_cross_talk(stdio):
    har, b0n = mark("SHAR"), mark("SB0N")
    assert (await stdio.call("add", user_message=f"先輩の目印は {har} です。", assistant_message="ok",
                             user_id=HAROIN)).startswith("stored 1")
    assert (await stdio.call("add", user_message=f"お父さんの目印は {b0n} です。", assistant_message="ok",
                             user_id=B0N)).startswith("stored 1")
    for user, own, other in ((HAROIN, har, b0n), (B0N, b0n, har)):
        found = await stdio.call("search", query=f"目印 {own} {other}", user_id=user)
        assert own in found and other not in found.split("(no memories found")[0]
        assert other not in await stdio.call("list_all", user_id=user, limit=500)


async def test_stdio_rejects_non_admin_namespaces(world):
    async with stdio_server() as stdio:
        await _test_stdio_rejects_non_admin_namespaces(stdio)


async def _test_stdio_rejects_non_admin_namespaces(stdio):
    outsider = support.snowflake()
    for tool, args in (("search", {"query": "x"}), ("list_all", {}),
                       ("add", {"user_message": "x", "assistant_message": "y"})):
        reply = await stdio.call(tool, user_id=outsider, **args)
        assert reply.startswith("(rejected: permission denied: user_id not in this MCP instance's allow-list")


async def test_stdio_survives_a_burst_of_calls(world):
    async with stdio_server() as stdio:
        await _test_stdio_survives_a_burst_of_calls(stdio)


async def _test_stdio_survives_a_burst_of_calls(stdio):
    import asyncio

    values = [mark("BURST") for _ in range(10)]
    replies = await asyncio.gather(*(
        stdio.call("add", user_message=f"先輩のバーストメモ {v} です。", assistant_message="ok") for v in values
    ))
    assert all(r.startswith("stored 1") for r in replies), replies
    listing = await stdio.call("list_all", limit=500)
    assert all(v in listing for v in values)
