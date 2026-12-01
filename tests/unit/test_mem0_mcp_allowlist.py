"""Issue #102: the bot-owned stdio mem0 MCP allow-lists the bot's admins,
while the shared HTTP daemon keeps the single-owner default."""

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

import config
import mcp_mem0_server as _m

ROOT = Path(__file__).resolve().parents[2]
OWNER = "573489206240870410"
OTHER_ADMIN = "1037285234200297522"
OUTSIDER = "111111111111111111"


def _stdio_allow_list(**env) -> str:
    """Import config in a clean interpreter and read the stdio spawn env."""
    child_env = {k: v for k, v in os.environ.items()
                 if k not in {"ADMIN_USER_IDS", "MEM0_MCP_ALLOWED_USER_IDS"}}
    child_env.update(env, PYTHON_DOTENV_DISABLED="1")
    out = subprocess.run(
        [sys.executable, "-c",
         "import config; print(config.MCP_SERVERS_MEMORY['mem0']['env']"
         "['MEM0_MCP_ALLOWED_USER_IDS'])"],
        cwd=ROOT, env=child_env, capture_output=True, text=True, timeout=60, check=True,
    )
    return out.stdout.strip()


class TestStdioSpawnEnv:
    def test_contains_admin_ids(self):
        value = _stdio_allow_list(ADMIN_USER_IDS=f"{OWNER},{OTHER_ADMIN}")
        assert set(value.split(",")) == {OWNER, OTHER_ADMIN}

    def test_drops_non_snowflake_admin_ids(self):
        value = _stdio_allow_list(ADMIN_USER_IDS=f"{OWNER},12345")
        assert value.split(",") == [OWNER]

    def test_explicit_env_wins(self):
        value = _stdio_allow_list(ADMIN_USER_IDS=f"{OWNER},{OTHER_ADMIN}",
                                  MEM0_MCP_ALLOWED_USER_IDS=OUTSIDER)
        assert value == OUTSIDER

    def test_helper_is_wired_into_stdio_env(self, monkeypatch):
        monkeypatch.delenv("MEM0_MCP_ALLOWED_USER_IDS", raising=False)
        monkeypatch.setattr(config, "ADMIN_USER_IDS", {int(OWNER), int(OTHER_ADMIN)})
        assert set(config._mem0_mcp_allowed_user_ids().split(",")) == {OWNER, OTHER_ADMIN}
        assert "MEM0_MCP_ALLOWED_USER_IDS" in config.MCP_SERVERS_MEMORY["mem0"]["env"]

    def test_blank_explicit_env_falls_back_to_admins(self, monkeypatch):
        monkeypatch.setenv("MEM0_MCP_ALLOWED_USER_IDS", "  ")
        monkeypatch.setattr(config, "ADMIN_USER_IDS", {int(OTHER_ADMIN)})
        assert config._mem0_mcp_allowed_user_ids() == OTHER_ADMIN


class TestServerAllowList:
    @pytest.fixture(autouse=True)
    def service_mocks(self, monkeypatch):
        for name in ("add_memories", "search_memories", "search_memories_smart",
                     "get_all_memories", "delete_memory"):
            monkeypatch.setattr(_m, name, AsyncMock(return_value=None))

    @pytest.mark.asyncio
    async def test_http_mode_without_override_rejects_non_default(self, monkeypatch):
        # The shared daemon may see ADMIN_USER_IDS in its env; only the
        # explicit MEM0_MCP_ALLOWED_USER_IDS may widen it.
        monkeypatch.setenv("MCP_HTTP_PORT", "8013")
        monkeypatch.setenv("ADMIN_USER_IDS", f"{OWNER},{OTHER_ADMIN}")
        monkeypatch.delenv("MEM0_MCP_ALLOWED_USER_IDS", raising=False)
        allowed = _m._configured_allowed_user_ids()
        assert allowed == frozenset({OWNER})
        monkeypatch.setattr(_m, "_ALLOWED_USER_IDS", allowed)
        out = await _m.search(query="q", user_id=OTHER_ADMIN)
        assert out == (
            "(rejected: permission denied: user_id not in this MCP instance's "
            "allow-list (MEM0_MCP_ALLOWED_USER_IDS))"
        )
        _m.search_memories.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_allow_listed_admin_passes(self, monkeypatch):
        monkeypatch.setenv("MEM0_MCP_ALLOWED_USER_IDS", f"{OWNER},{OTHER_ADMIN}")
        monkeypatch.setattr(_m, "_ALLOWED_USER_IDS", _m._configured_allowed_user_ids())
        _m.search_memories.return_value = [{"memory": "freezer fact"}]
        out = await _m.search(query="q", user_id=OTHER_ADMIN)
        assert "freezer fact" in out
        assert _m.search_memories.await_args.kwargs["user_id"] == OTHER_ADMIN

    @pytest.mark.asyncio
    async def test_denial_is_logged(self, monkeypatch, caplog):
        monkeypatch.setattr(_m, "_ALLOWED_USER_IDS", frozenset({OWNER}))
        with caplog.at_level("WARNING", logger="mem0-mcp"):
            out = await _m.add(user_message="u", assistant_message="a", user_id=OUTSIDER)
        assert "allow-list" in out
        assert any("not allow-listed" in r.getMessage() for r in caplog.records)
        _m.add_memories.assert_not_awaited()
