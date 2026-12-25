"""Only the owner may use tools that reach this host (ADR-0081)."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import config
from bot_commands import free_code_slash
from bot_pipeline import publish
from services import host_tools, mcp_selector, mcp_semantic_selector
from services.claude_api import tool_catalog, tools
from services.codex_app_server import entry as codex_entry
from services.codex_app_server import mcp_bridge

OWNER, ADMIN = 11, 22


@pytest.fixture(autouse=True)
def _people(monkeypatch):
    monkeypatch.setattr(config, "HOST_TOOLS_ALLOWED_USER_IDS", {OWNER})
    monkeypatch.setattr(config, "ADMIN_USER_IDS", {OWNER, ADMIN})
    monkeypatch.setattr(config, "SECOND_OPINION_ENABLED", True)


def _names(user_id, *, search):
    return {t["name"] for t in tool_catalog.build_advertised_tools(
        restricted=False, live_handles={}, always_keys={"mem0"},
        hot_keys={"mem0", "playwright"} if user_id == OWNER else {"mem0"},
        user_id=user_id, tool_search_enabled=search, agent_tool_schema=None)}


@pytest.mark.parametrize("search", [True, False])
def test_catalog_offers_host_tools_to_the_owner_only(search):
    assert host_tools.HOST_TOOLS <= _names(OWNER, search=search)
    for user_id in (ADMIN, None):
        names = _names(user_id, search=search)
        assert not names & host_tools.HOST_TOOLS
        assert not any(n.startswith("mcp__playwright__") for n in names)
        assert {"TodoWrite", "Skill", "mcp__mem0__search"} <= names


def test_every_builtin_tool_is_classified():
    """A new builtin must be put on one side on purpose."""
    assert set(tools.BUILTIN_TOOLS) == host_tools.HOST_TOOLS | {"TodoWrite", "Scratchpad", "Skill"}


@pytest.mark.parametrize("name", [
    *sorted(host_tools.HOST_TOOLS),
    *sorted(a for a, t in tools.BUILTIN_TOOL_ALIASES.items() if t in host_tools.HOST_TOOLS)])
async def test_execution_is_refused_even_if_the_model_calls_it(name, monkeypatch):
    ran = AsyncMock(return_value="ran")
    canonical = tools.BUILTIN_TOOL_ALIASES.get(name, name)
    monkeypatch.setattr(tools.BUILTIN_TOOLS[canonical], "handler", ran)
    context = tools.ToolContext(cwd="/", restricted=False, channel_id=1)
    with pytest.raises(PermissionError):
        await tools.execute_builtin_tool(name, {}, context)
    ran.assert_not_awaited()
    context.host_tools = True
    assert await tools.execute_builtin_tool(name, {}, context) == "ran"


def test_browser_server_is_never_selected_for_others(monkeypatch):
    monkeypatch.setattr(mcp_selector, "MCP_SERVERS_HEAVY", {"playwright": {"command": "x"}})
    monkeypatch.setattr(mcp_selector, "filter_enabled_mcp_configs", lambda c: c)
    text = "playwright でスクリーンショット撮って"
    assert "playwright" in mcp_selector.pick_mcp_servers(text, user_id=OWNER)
    assert "playwright" not in mcp_selector.pick_mcp_servers(text, user_id=ADMIN)
    assert "playwright" not in mcp_selector.pick_mcp_servers(text)
    for allowed in (mcp_semantic_selector._server_allowed, tool_catalog._server_allowed,
                    mcp_bridge.server_allowed):
        assert allowed("playwright", OWNER) and not allowed("playwright", ADMIN)
    assert mcp_bridge.server_allowed("mem0", ADMIN)


async def test_codex_gives_others_no_host_thread(monkeypatch):
    monkeypatch.setenv("CODEX_RESTRICTED_ENABLED", "true")
    monkeypatch.setattr(codex_entry, "CODEX_APP_SERVER_ENABLED", True)
    monkeypatch.setattr(codex_entry, "get_manager", Mock(side_effect=AssertionError("host thread")))
    task = AsyncMock(return_value=SimpleNamespace(final_text="ok"))
    monkeypatch.setattr("services.codex_app_server.auxiliary.run_task", task)
    assert await codex_entry.call_with_tools("hi", 1, {}, user_id=ADMIN) == ("ok", None, False)
    task.assert_awaited_once()


@pytest.mark.parametrize("user_id,runs", [(OWNER, True), (ADMIN, False)])
async def test_shell_backed_slash_commands_are_for_the_owner(user_id, runs):
    response = SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock(side_effect=RuntimeError("ran")))
    interaction = SimpleNamespace(user=SimpleNamespace(id=user_id), channel_id=5, response=response)
    deps = SimpleNamespace(is_admin=lambda _u: True)
    if runs:
        with pytest.raises(RuntimeError, match="ran"):
            await free_code_slash._run(interaction, deps, None, "")
    else:
        await free_code_slash._run(interaction, deps, None, "")
        response.defer.assert_not_awaited()
        assert response.send_message.await_args.kwargs == {"ephemeral": True}


@pytest.mark.parametrize("user_id", [OWNER, ADMIN])
async def test_replies_attach_host_files_for_the_owner_only(user_id):
    images, files, normalize = Mock(return_value=[]), Mock(return_value=[]), Mock(side_effect=lambda t: t)
    sent = SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(id=99)))
    deps = publish.PublishDeps(
        normalize_image_filenames=normalize, extract_image_paths=images, extract_file_paths=files,
        is_attach_ignored=Mock(return_value=False), archive_images=Mock(return_value=[]),
        bind_response_message=Mock(), parse_segments=Mock(return_value=[]),
        mask_code_blocks=lambda t: t, has_tables=Mock(return_value=False), has_math=Mock(return_value=False),
        split_message=lambda t: [t], reply_chain_sender=Mock(return_value=sent),
        send_segmented=AsyncMock(), log_math_presentation=Mock())
    renderer = SimpleNamespace(live_sent_any=False, committed="", delivery_message_ids=[],
                               render_incremental=AsyncMock(), final_delivered=False,
                               rendered_images=[], rendered_image_message_ids={})
    await publish.publish_response(
        message=SimpleNamespace(channel=SimpleNamespace(id=7), id=70, author=SimpleNamespace(id=user_id)),
        bot_user=SimpleNamespace(id=1), renderer=renderer, response_text="/home/ubuntu/notes.txt",
        caller_is_admin=True, attachment_rejections=[], deps=deps, delivery_state=publish.DeliveryState())
    owner = user_id == OWNER
    images.assert_called_once_with("/home/ubuntu/notes.txt", admin=owner)
    assert files.called is owner and normalize.called is owner


@pytest.mark.parametrize("user_id", [OWNER, ADMIN])
async def test_a_turn_applies_the_gate_to_resumed_servers_and_calls(user_id, monkeypatch, tmp_state_dir):
    """The whole turn: a resumed session still lists playwright, and the model calls Read."""
    from services.claude_api import entry
    from tests import _entry_turn_harness as harness

    harness.install(monkeypatch)
    monkeypatch.setattr(entry, "MCP_SERVERS", {"playwright": {"command": "x"}})
    monkeypatch.setattr(entry, "_resolve_session",
                        lambda *_a: ({"playwright": {"command": "x"}}, True))
    pools = []
    real_pool = entry.McpPool
    monkeypatch.setattr(entry, "McpPool",
                        lambda **kw: pools.append(set(kw["available_configs"])) or real_pool(**kw))
    monkeypatch.setattr(entry, "_eager_mcp_keys", lambda *_a: [])
    ran = AsyncMock(return_value="ran")
    monkeypatch.setattr(tools.BUILTIN_TOOLS["Read"], "handler", ran)
    _text, calls = await harness.run_turn(
        monkeypatch, "hi", 100000000000192, harness.tool_turn("t1", "Read"), harness.end_turn("done"),
        user_id=user_id)
    owner = user_id == OWNER
    offered = {t.get("name") for t in calls[0]["tools"]}
    assert ("Read" in offered) is owner
    assert ("playwright" in pools[0]) is owner
    assert ran.await_count == (1 if owner else 0)
    if not owner:
        assert host_tools.DENIED in str(calls[1]["messages"][-1])
