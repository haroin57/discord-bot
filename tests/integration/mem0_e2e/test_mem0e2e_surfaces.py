"""A. Non-MCP callers of Mem0: the hook daemon, /ready and the slash commands.

* ``mem0_hook_daemon.py`` -- the UserPromptSubmit hook's unix-socket daemon,
  run in-process against the lane store with ``SOCK_PATH`` moved to tmp.
* ``/ready`` -- ``services.health_server.HealthServer`` served on an
  ephemeral loopback port; only the ``mem0`` subsystem is asserted.
* ``/remember`` ``/recall`` ``/forget`` -- the real ``bot_commands.memory``
  handlers on a ``CommandTree`` with an interaction double.
"""

from __future__ import annotations

import asyncio
import os
import stat
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import _mem0e2e_support as support
from _mem0e2e_support import mark

pytestmark = [pytest.mark.mem0_e2e]

ISSUE_136 = "#136 legacy get_all_memories() silently caps at mem0's default 100 rows"
ISSUE_RESURFACE = "#141"



# ---------------------------------------------------------------------------
# Hook daemon (unix socket)
# ---------------------------------------------------------------------------

@pytest.fixture
async def hook_daemon(world, monkeypatch):
    # The daemon inserts the production tree into sys.path at import on
    # kanae-prod (#135 removes it). Import it only after services.mem0 is
    # loaded from this tree, and drop that entry again right away.
    import services.mem0.format  # noqa: F401
    import services.mem0.search  # noqa: F401

    monkeypatch.setattr(sys, "path", list(sys.path))
    import mem0_hook_daemon as daemon

    monkeypatch.setattr(sys, "path", [p for p in sys.path if p.rstrip("/") != "/home/ubuntu/discord-bot"])
    support.assert_no_production_modules()
    sock_dir = Path(tempfile.mkdtemp(prefix="m0h-"))
    sock_path = str(sock_dir / "hook.sock")
    monkeypatch.setattr(daemon, "SOCK_PATH", sock_path)
    server = asyncio.create_task(daemon.main(), name="mem0-hook-daemon")
    await support.async_wait_until(lambda: os.path.exists(sock_path) or server.done(),
                                   timeout=10, what="hook socket")
    assert not server.done(), server.exception() if server.done() else None
    try:
        yield SimpleNamespace(module=daemon, path=sock_path, user=daemon.USER_ID)
    finally:
        server.cancel()
        await asyncio.gather(server, return_exceptions=True)
        support.assert_no_production_modules()
        for leftover in sock_dir.glob("*"):
            leftover.unlink()
        sock_dir.rmdir()


async def ask(path: str, payload: bytes, *, half_close: bool = True, timeout: float = 15.0) -> str:
    reader, writer = await asyncio.open_unix_connection(path)
    writer.write(payload)
    await writer.drain()
    if half_close:
        writer.write_eof()
    data = await asyncio.wait_for(reader.read(), timeout=timeout)
    writer.close()
    return data.decode("utf-8")


async def test_hook_daemon_answers_queries_for_its_fixed_user(hook_daemon, world, script):
    value = mark("HOOK")
    await world.add(hook_daemon.user, f"先輩は {value} というシンセを使っています。")
    other = mark("OTHER")
    await world.add(support.snowflake(), f"他人は {other} というシンセを使っています。")
    block = await ask(hook_daemon.path, f"{value} のシンセって何\n".encode())
    assert value in block and other not in block
    assert oct(stat.S_IMODE(os.stat(hook_daemon.path).st_mode)) == "0o600"


async def test_hook_daemon_empty_line_and_garbage_return_empty(hook_daemon, world, script):
    assert await ask(hook_daemon.path, b"\n") == ""
    assert await ask(hook_daemon.path, b"") == ""
    assert isinstance(await ask(hook_daemon.path, b"\xff\xfe\x00broken utf8\n"), str)


async def test_hook_daemon_slow_client_is_cut_off(hook_daemon, monkeypatch):
    real_wait_for = asyncio.wait_for

    async def short_wait_for(awaitable, timeout):
        return await real_wait_for(awaitable, min(timeout, 0.3))

    monkeypatch.setattr(hook_daemon.module, "asyncio",
                        SimpleNamespace(wait_for=short_wait_for, start_unix_server=asyncio.start_unix_server))
    reader, writer = await asyncio.open_unix_connection(hook_daemon.path)
    data = await real_wait_for(reader.read(), timeout=10)  # never sends a line
    assert data == b""
    writer.close()
    assert await ask(hook_daemon.path, b"\n") == "", "daemon stopped serving after a slow client"


async def test_hook_daemon_concurrent_clients_get_their_own_answers(hook_daemon, world, script):
    topics = ["猫の名前", "ドラムの練習", "ハイボールの銘柄", "院試の科目",
              "長野の天気", "ギターの弦", "珈琲の豆", "映画の感想"]
    values = {topic: mark("CONC") for topic in topics}
    for topic, value in values.items():
        await world.add(hook_daemon.user, f"先輩の{topic}についてのメモは {value} です。")
    answers = await asyncio.gather(*(
        ask(hook_daemon.path, f"先輩の{topic}についてのメモ {value}\n".encode())
        for topic, value in values.items()))
    for value, answer in zip(values.values(), answers, strict=True):
        assert value in answer


async def test_hook_search_client_against_daemon(hook_daemon, world, script, monkeypatch, capsys):
    import mem0_hook_search

    value = mark("CLI")
    await world.add(hook_daemon.user, f"先輩は {value} のハイボールが好きです。")
    monkeypatch.setattr(mem0_hook_search, "SOCK_PATH", hook_daemon.path)
    # The hook client is synchronous; a worker thread lets this loop serve it.
    await asyncio.to_thread(mem0_hook_search.main, f"{value} のハイボール")
    assert value in capsys.readouterr().out


# ---------------------------------------------------------------------------
# /ready mem0 subsystem
# ---------------------------------------------------------------------------

async def _ready(monkeypatch, **env) -> dict:
    from aiohttp.test_utils import TestClient, TestServer

    from services.health_server import HealthServer

    for key, value in env.items():
        monkeypatch.setenv(key, value)
    client = TestClient(TestServer(HealthServer(bot=None).app, host="127.0.0.1"))
    await client.start_server()
    try:
        response = await client.get("/ready")
        payload = await response.json()
    finally:
        await client.close()
    return payload["subsystems"]["mem0"]


async def test_ready_reports_reachable_chroma(world, monkeypatch):
    assert await _ready(monkeypatch) == {"ok": True, "mode": "server"}


async def test_ready_reports_unreachable_chroma(world, monkeypatch):
    state = await _ready(monkeypatch, CHROMA_PORT=str(support.free_port()), HEALTH_MEM0_TIMEOUT_SECONDS="1")
    assert state["ok"] is False and state["reason"].startswith("heartbeat_failed")


async def test_ready_embedded_mode_checks_the_store_directory(world, monkeypatch):
    from config import STATE_DIR

    (Path(STATE_DIR) / "mem0_db").mkdir(parents=True, exist_ok=True)
    assert await _ready(monkeypatch, CHROMA_MODE="embedded") == {"ok": True, "mode": "embedded"}
    missing = Path(STATE_DIR) / f"absent-{uuid.uuid4().hex[:6]}"
    state = await _ready(monkeypatch, CHROMA_MODE="embedded", MEM0_EMBEDDED_PATH=str(missing))
    assert state == {"ok": False, "reason": "embedded_store_missing"}


# ---------------------------------------------------------------------------
# Slash commands (/remember /recall /forget)
# ---------------------------------------------------------------------------

class Commands:
    def __init__(self, admins):
        import discord
        from discord import app_commands

        from bot_commands import memory

        self.tree = app_commands.CommandTree(discord.Client(intents=discord.Intents.none()))
        memory.register(self.tree, SimpleNamespace(is_admin=lambda user: user.id in admins))

    async def run(self, name: str, user_id: int, **kwargs) -> str:
        sent: list[str] = []

        async def followup(content=None, **_kw):
            sent.append(str(content))

        async def response(content=None, **_kw):
            sent.append(str(content))

        interaction = SimpleNamespace(
            user=SimpleNamespace(id=user_id), id=int(support.snowflake()), channel_id=1, guild_id=2,
            created_at=datetime.now(timezone.utc),
            response=SimpleNamespace(defer=AsyncMock(), send_message=response),
            followup=SimpleNamespace(send=followup),
        )
        await self.tree.get_command(name).callback(interaction, **kwargs)
        return "\n".join(sent)


@pytest.fixture
def commands(world, ids):
    return Commands({ids.haroin, ids.b0n})


async def _id_of(world, user_id, needle: str) -> str:
    for row in await world.rows(user_id):
        if needle in str(row.get("memory")):
            return str(row["id"])
    raise AssertionError(f"{needle} not stored for {user_id}")


async def test_recall_lists_only_the_callers_memories(commands, world, ids, script):
    own, other = mark("OWN"), mark("OTHER")
    await world.add(ids.haroin, f"先輩は {own} を持っています。")
    await world.add(ids.b0n, f"お父さんは {other} を持っています。")
    listing = await commands.run("recall", ids.haroin, query=None, as_of=None, known_at=None, history=False)
    assert own in listing and other not in listing


async def test_nonadmin_is_refused_by_memory_commands(commands, world, ids, script):
    secret = mark("SECRET")
    await world.add(ids.haroin, f"先輩の {secret} は秘密です。")
    reply = await commands.run("recall", ids.outsider, query=None, as_of=None, known_at=None, history=False)
    assert "管理者" in reply and secret not in reply


async def test_forget_by_id_removes_the_memory_from_store_and_recall(commands, discord, world, ids, script, request):
    if not world.alpha:
        request.applymarker(pytest.mark.xfail(
            strict=True, reason=f"{ISSUE_RESURFACE} deleted facts come back as BM25-only hits"))
    value = mark("FORGET")
    await discord.send(ids.haroin, f"かなえ 覚えておいて。先輩は {value} の店によく行きます。")
    memory_id = await _id_of(world, ids.haroin, value)
    reply = await commands.run("forget", ids.haroin, query=None, record_id=memory_id)
    assert "削除" in reply
    assert not any(value in t for t in await world.texts(ids.haroin))
    turn = await discord.send(ids.haroin, f"かなえ 先輩がよく行く {value} の店ってどこだっけ")
    assert value not in turn.prompt.split("<trusted_user_input>")[0], "a forgotten memory was recalled"


async def test_forget_refuses_another_users_memory_id(commands, world, ids, script):
    value = mark("FATHER")
    await world.add(ids.b0n, f"お父さんは {value} を予約しています。")
    foreign = await _id_of(world, ids.b0n, value)
    reply = await commands.run("forget", ids.haroin, query=None, record_id=foreign)
    assert "見つかりません" in reply
    assert any(value in t for t in await world.texts(ids.b0n))


async def test_forget_reaches_memories_beyond_the_first_hundred(commands, world, ids, script, request):
    if not world.alpha:
        request.applymarker(pytest.mark.xfail(strict=True, reason=ISSUE_136))
    mem = world.mem0.client._get_mem0()
    owner = str(ids.haroin)
    for i in range(105):
        await asyncio.to_thread(mem.add, [{"role": "user", "content": f"bulk fact {i} {uuid.uuid4().hex}"}],
                                user_id=owner, infer=False)
    rows = await world.rows(ids.haroin)
    assert len(rows) == 105, f"listing returned {len(rows)} of 105 rows"
    target = rows[-1]
    reply = await commands.run("forget", ids.haroin, query=None, record_id=str(target["id"]))
    assert "見つかりません" not in reply
    assert str(target["id"]) not in {str(r["id"]) for r in await world.rows(ids.haroin)}


async def test_remember_command_is_recalled_in_conversation(commands, discord, world, ids, script):
    value = mark("REMEMBER")
    reply = await commands.run("remember", ids.haroin, text=f"先輩は {value} の会員です。", subject=None,
                               scope="auto", kind="fact", case_id=None, valid_from=None, valid_to=None)
    assert reply
    listing = await commands.run("recall", ids.haroin, query=value, as_of=None, known_at=None, history=False)
    assert value in listing
