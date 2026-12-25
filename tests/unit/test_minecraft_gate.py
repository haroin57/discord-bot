"""Minecraft control gate: policy, confirmation flow, and bot wiring (ADR-0079)."""
from __future__ import annotations

import asyncio
import importlib.util
import os
import tempfile
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CALL, APPROVE = "c" * 40, "a" * 40


@pytest.fixture
def gate(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("mc_gate", ROOT / "infra/minecraft-gate/gate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    props = tmp_path / "server.properties"
    props.write_text("#h\ndifficulty=easy\nmotd=old\nspawn-protection=0\nwhite-list=true\n")
    module.sent = []
    monkeypatch.setattr(module, "PROPERTIES", props)
    monkeypatch.setattr(module, "STATE", tmp_path / "state")
    monkeypatch.setattr(module, "run_console", lambda cmd, *_: module.sent.append(cmd) or [f"ran {cmd}"])
    monkeypatch.setattr(module, "restart_server", lambda *_: module.sent.append("RESTART") or "restarted")
    monkeypatch.setenv("GATE_CALL_TOKEN", CALL)
    monkeypatch.setenv("GATE_APPROVE_TOKEN", APPROVE)
    return module


@pytest.mark.parametrize("cmd", [
    "list", "/time set day", "time set 13000", "weather clear", "weather rain 600",
    "gamerule advance_time false", "gamerule minecraft:keep_inventory", "gamemode creative haroin",
    "gamemode survival .bedrock_name", "tp haroin 1 64 -2", "tp haroin .friend",
    "give @a minecraft:torch 64", "whitelist add .friend", "whitelist list",
])
def test_immediate(gate, cmd):
    assert gate.op_command({"command": cmd})["status"] == "sent"
    assert gate.sent == [cmd.removeprefix("/")]


@pytest.mark.parametrize("cmd", [
    "op haroin", "deop haroin", "ban x", "ban-ip 1.2.3.4", "stop", "reload", "restart",
    "whitelist off", "whitelist remove x", "execute as @a run op x", "minecraft:op x", "data get entity x",
    "time set day\nop x", "time set day\rop x", "time set day\u2028op x", "list; op x", "list op x",
    "gamerule a b c", "tp @e 0 0 0", "time set ١٢", "setblock ١ 2 3 stone", "worker shear 1", "function x:y", "", "/", "//list",
    "fill ~ ~ ~ ~ ~ ~ air", "fill 0 0 0 1 1 1 command_block", "setblock 0 0 0 chain_command_block",
    "setblock 0 64 0 oak_sign{front_text:{}}", "give x command_block", "give x stone 1 x", "x" * 300,
])
def test_refused(gate, cmd):
    with pytest.raises(gate.Refused):
        gate.op_command({"command": cmd})
    assert gate.sent == []


@pytest.mark.parametrize("bad", [None, 1, ["list"]])
def test_refuses_non_string(gate, bad):
    with pytest.raises(gate.Refused):
        gate.op_command({"command": bad})


@pytest.mark.parametrize("cmd", [
    "fill 0 60 0 9 60 9 minecraft:oak_planks", "fill 0 60 0 9 60 9 air replace oak_planks",
    "setblock 1 2 3 oak_stairs[facing=north]", "kick someone", "gamerule random_tick_speed 9999",
])
def test_confirm_runs_only_after_approval_and_once(gate, cmd):
    asked = gate.op_command({"command": cmd})
    assert asked["status"] == "confirmation_required" and cmd in asked["preview"]
    assert gate.sent == []
    assert gate.op_approve({"code": asked["code"]})["status"] == "done"
    assert gate.sent == [cmd]
    with pytest.raises(gate.Refused):
        gate.op_approve({"code": asked["code"]})
    assert gate.sent == [cmd]


def test_fill_preview_shows_volume(gate):
    assert "100 ブロック" in gate.op_command({"command": "fill 9 60 0 0 60 9 air"})["preview"]


def test_pending_expires(gate, monkeypatch):
    code = gate.op_restart({})["code"]
    now = gate.time.monotonic()
    monkeypatch.setattr(gate.time, "monotonic", lambda: now + gate.PENDING_TTL_S + 1)
    with pytest.raises(gate.Refused):
        gate.op_approve({"code": code})
    assert "RESTART" not in gate.sent


def test_wrong_codes_drop_everything_pending(gate):
    code = gate.op_restart({})["code"]
    wrong = "0000" if code != "0000" else "1111"
    for _ in range(gate.MAX_BAD_CODES):
        with pytest.raises(gate.Refused):
            gate.op_approve({"code": wrong})
    with pytest.raises(gate.Refused):
        gate.op_approve({"code": code})


def test_pending_is_bounded(gate):
    for _ in range(gate.MAX_PENDING):
        gate.op_command({"command": "kick x"})
    with pytest.raises(gate.Refused):
        gate.op_command({"command": "kick x"})


def test_property_backup_and_encoding(gate):
    asked = gate.op_property({"key": "motd", "value": "先輩の鯖"})
    assert "motd=old" in gate.PROPERTIES.read_text()
    gate.op_approve({"code": asked["code"]})
    text = gate.PROPERTIES.read_text()
    assert "motd=\\u5148\\u8f29\\u306e\\u9bd6\n" in text and "white-list=true" in text
    [backup] = gate.STATE.iterdir()
    assert "motd=old" in backup.read_text()


@pytest.mark.parametrize("key,value", [
    ("white-list", "false"), ("online-mode", "false"), ("enable-rcon", "true"), ("max-players", "999"),
    ("difficulty", "easy\nonline-mode=false"), ("motd", "a\nb"), ("motd", "a\\u000ab"), ("view-distance", "32"),
    ("spawn-protection", "٣"), ("difficulty", None), ("force-gamemode", "true\n"),
])
def test_property_refused(gate, key, value):
    with pytest.raises(gate.Refused):
        gate.op_property({"key": key, "value": value})


def test_addresses_are_redacted(gate):
    lines = gate.clean([
        "haroin[/203.0.113.9:51234] logged in", "x[/[2001:db8:1:2:3:4:5:6]:19132] joined",
        "[12:34:56 INFO]: hi", "LibDataChannel noise"])
    assert lines == ["haroin[/[IP]] logged in", "x[/[IP]] joined", "[12:34:56 INFO]: hi"]


# --- over the real socket ----------------------------------------------------
@pytest.fixture
def live(gate):
    directory = tempfile.mkdtemp(dir="/tmp", prefix="mcg")  # unix paths are limited to ~100 bytes
    path = os.path.join(directory, "g.sock")
    server = gate.Server(path, gate.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield gate, path
    server.shutdown()
    server.server_close()
    os.unlink(path)
    os.rmdir(directory)


async def test_tokens_are_separate(live):
    from services.minecraft_gate import gate_request
    gate, path = live
    asked = await gate_request("/restart", {}, socket_path=path, token=CALL)
    for token in (CALL, "x", "x" * 40):
        with pytest.raises(RuntimeError, match="unauthorized"):
            await gate_request("/approve", {"code": asked["code"]}, socket_path=path, token=token)
    with pytest.raises(RuntimeError, match="unauthorized"):
        await gate_request("/command", {"command": "list"}, socket_path=path, token=APPROVE)
    assert "RESTART" not in gate.sent
    done = await gate_request("/approve", {"code": asked["code"]}, socket_path=path, token=APPROVE)
    assert done["status"] == "done" and gate.sent[-1] == "RESTART"


async def test_owner_message_approves(live, monkeypatch):
    import config
    from services import minecraft_gate as client
    gate, path = live
    monkeypatch.setattr(config, "MINECRAFT_ALLOWED_USER_IDS", {1})
    monkeypatch.setattr(config, "MINECRAFT_GATE_SOCKET", path)
    monkeypatch.setenv("MINECRAFT_GATE_APPROVE_TOKEN", APPROVE)
    code = gate.op_command({"command": "kick x"})["code"]
    assert await client.handle_approval(f"実行 {code}", 2) is None
    assert await client.handle_approval("マイクラを再起動して", 1) is None
    assert gate.sent == []
    assert "実行しました: /kick x" in await client.handle_approval(f"実行　{code}", 1)
    assert gate.sent == ["kick x"]
    assert "実行していません" in await client.handle_approval(f"実行 {code}", 1)


async def test_approval_reports_dead_gate(monkeypatch):
    import config
    from services import minecraft_gate as client
    monkeypatch.setattr(config, "MINECRAFT_ALLOWED_USER_IDS", {1})
    monkeypatch.setattr(config, "MINECRAFT_GATE_SOCKET", "/tmp/no-such-gate.sock")
    monkeypatch.setenv("MINECRAFT_GATE_APPROVE_TOKEN", APPROVE)
    assert "うまくいきませんでした" in await client.handle_approval("実行 1234", 1)


@pytest.mark.parametrize("text,code", [
    ("実行 1234", "1234"), ("実行1234。", "1234"), ("実行　１２３４", "1234"),
    ("実行 12345", None), ("実行 1234 して", None), ("「実行 1234」", None), ("", None),
])
def test_parse_approval(text, code):
    from services.minecraft_gate import parse_approval
    assert parse_approval(text) == code


# --- bot wiring --------------------------------------------------------------
def test_only_the_owner_gets_the_tools(monkeypatch):
    import config
    from services import mcp_selector
    from services.claude_api import tool_catalog
    from services.codex_app_server import mcp_bridge
    monkeypatch.setattr(config, "ADMIN_USER_IDS", {1, 2})
    for module in (config, mcp_selector, tool_catalog):
        monkeypatch.setattr(module, "MINECRAFT_ALLOWED_USER_IDS", {1})
    monkeypatch.setattr(mcp_selector, "MCP_SERVERS_MINECRAFT", {"minecraft": {"command": "x"}})
    for user, allowed in ((1, True), (2, False), (None, False)):
        assert ("minecraft" in mcp_selector.pick_mcp_servers("マイクラの時間を朝にして", user_id=user)) is allowed
        assert tool_catalog._server_allowed("minecraft", user) is allowed
        assert mcp_bridge.server_allowed("minecraft", user) is allowed
    assert "minecraft" not in mcp_selector.pick_mcp_servers("おはよう", user_id=1)


def test_tool_server_never_gets_the_approve_token(monkeypatch):
    from services.claude_api.subprocess_runner import build_allowlisted_env
    monkeypatch.setenv("MINECRAFT_GATE_APPROVE_TOKEN", APPROVE)
    assert "MINECRAFT_GATE_APPROVE_TOKEN" not in build_allowlisted_env({})
    source = (ROOT / "mcp_minecraft_server.py").read_text() + (ROOT / "config/__init__.py").read_text()
    assert 'environ["MINECRAFT_GATE_APPROVE_TOKEN"]' not in source
    assert 'environ.get("MINECRAFT_GATE_APPROVE_TOKEN"' not in source


async def test_tool_server_lists_expected_tools():
    import mcp_minecraft_server
    names = {tool.name for tool in await mcp_minecraft_server.mcp.list_tools()}
    assert names == {"status", "log", "command", "set_property", "restart"}


def test_approval_runs_before_the_model():
    source = (ROOT / "bot.py").read_text()
    body = source[source.index("async def on_message"):]
    assert body.index("admitted.caller_is_admin") < body.index("handle_approval(") < body.index("resolve_provider(")
