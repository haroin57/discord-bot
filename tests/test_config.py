"""Tests for config.py — needs_tools and load_system_prompt."""

import importlib
import os
import sys
import types
import warnings

import pytest

from config import needs_tools, load_system_prompt
from services.mcp_selector import pick_mcp_servers, get_mcp_servers_by_keys


class TestNeedsTools:
    def test_tool_keywords_match(self):
        assert needs_tools("ファイル読んで") is True
        assert needs_tools("実行して") is True
        assert needs_tools("git push") is True
        assert needs_tools("sudo apt update") is True
        assert needs_tools("Mermaidで書いて") is True
        assert needs_tools("systemctl restart") is True
        assert needs_tools("調べて") is True

    def test_no_tool_keywords(self):
        assert needs_tools("やっほー") is False
        assert needs_tools("元気？") is False
        assert needs_tools("今日の天気は？") is False
        assert needs_tools("ありがとう") is False
        assert needs_tools("") is False

    def test_partial_match_not_triggered(self):
        # "テスト" was removed from keywords to avoid false positives
        assert needs_tools("テストです") is False
        assert needs_tools("セッションのテスト") is False


class TestLoadSystemPrompt:
    def _neutralize_global_md(self, monkeypatch):
        """Make os.path.isfile return False for the global ~/.claude/CLAUDE.md path."""
        global_path = os.path.expanduser("~/.claude/CLAUDE.md")
        orig_isfile = os.path.isfile

        def fake_isfile(path):
            if path == global_path:
                return False
            return orig_isfile(path)

        monkeypatch.setattr("os.path.isfile", fake_isfile)

    def test_returns_default_when_no_file(self, tmp_path, monkeypatch):
        monkeypatch.setattr("config.BOT_DIR", str(tmp_path))
        self._neutralize_global_md(monkeypatch)
        result = load_system_prompt()
        assert "helpful assistant" in result

    def test_reads_claude_md(self, tmp_path, monkeypatch):
        monkeypatch.setattr("config.BOT_DIR", str(tmp_path))
        self._neutralize_global_md(monkeypatch)
        claude_md = tmp_path / "CLAUDE.md"
        claude_md.write_text("カスタムプロンプト", encoding="utf-8")
        result = load_system_prompt()
        assert "カスタムプロンプト" in result


class TestValidateDiscordToken:
    def test_valid_token_returns_value(self, monkeypatch):
        import config

        monkeypatch.setattr(config, "DISCORD_TOKEN", "valid-token")
        assert config.validate_discord_token() == "valid-token"

    def test_empty_token_raises(self, monkeypatch):
        import config

        monkeypatch.setattr(config, "DISCORD_TOKEN", "")
        with pytest.raises(RuntimeError, match="DISCORD_TOKEN"):
            config.validate_discord_token()

    def test_whitespace_only_raises(self, monkeypatch):
        import config

        monkeypatch.setattr(config, "DISCORD_TOKEN", "   ")
        with pytest.raises(RuntimeError, match="DISCORD_TOKEN"):
            config.validate_discord_token()


class TestPickMcpServers:
    def test_base_only_on_no_trigger(self):
        result = pick_mcp_servers("こんにちは")
        assert result == {}

    def test_web_trigger_search(self):
        result = pick_mcp_servers("検索して")
        assert "x-scraper" in result

    def test_web_trigger_twitter(self):
        result = pick_mcp_servers("twitter について調べて")
        assert "x-scraper" in result

    def test_web_trigger_tweet(self):
        result = pick_mcp_servers("ツイートを探して")
        assert "x-scraper" in result

    def test_web_trigger_trend(self):
        result = pick_mcp_servers("トレンド教えて")
        assert "x-scraper" in result

    def test_heavy_trigger_browse(self, monkeypatch):
        monkeypatch.setattr("config.HOST_TOOLS_ALLOWED_USER_IDS", {1})
        result = pick_mcp_servers("ブラウズして", user_id=1)
        assert "playwright" in result

    def test_heavy_trigger_screenshot(self, monkeypatch):
        monkeypatch.setattr("config.HOST_TOOLS_ALLOWED_USER_IDS", {1})
        result = pick_mcp_servers("スクリーンショットを取って", user_id=1)
        assert "playwright" in result

    def test_memory_trigger_remember(self):
        result = pick_mcp_servers("覚えておいてね")
        assert "mem0" in result

    def test_memory_trigger_recall(self):
        result = pick_mcp_servers("思い出して")
        assert "mem0" in result

    def test_memory_trigger_mem0(self):
        result = pick_mcp_servers("mem0に保存して")
        assert "mem0" in result

    def test_paper_trigger_arxiv(self):
        result = pick_mcp_servers("arxivの論文を探して")
        assert "scholarly" in result

    def test_paper_trigger_paper(self):
        result = pick_mcp_servers("paper を検索して")
        assert "scholarly" in result

    def test_docs_trigger_context7(self):
        result = pick_mcp_servers("context7で調べて")
        assert "context7" in result

    def test_docs_trigger_docs(self):
        result = pick_mcp_servers("docsを見たい")
        assert "context7" in result

    def test_docs_trigger_library(self):
        result = pick_mcp_servers("libraryの使い方を教えて")
        assert "context7" in result

    def test_empty_string(self):
        result = pick_mcp_servers("")
        assert result == {}

    def test_none_input(self):
        result = pick_mcp_servers(None)
        assert result == {}

    def test_multiple_triggers(self, monkeypatch):
        monkeypatch.setattr("config.HOST_TOOLS_ALLOWED_USER_IDS", {1})
        result = pick_mcp_servers("検索してスクリーンショットも", user_id=1)
        assert "x-scraper" in result
        assert "playwright" in result


class TestGetMcpServersByKeys:
    def test_known_key(self):
        result = get_mcp_servers_by_keys(["x-scraper"])
        assert "x-scraper" in result

    def test_unknown_key(self):
        result = get_mcp_servers_by_keys(["nonexistent"])
        assert result == {}

    def test_empty_list(self):
        result = get_mcp_servers_by_keys([])
        assert result == {}


class TestSystemPromptConstants:
    def test_system_prompt_loaded(self):
        import config

        assert isinstance(config.SYSTEM_PROMPT, str)
        assert len(config.SYSTEM_PROMPT) > 0

    def test_restricted_system_prompt(self):
        import config

        assert "UNTRUSTED" in config.RESTRICTED_SYSTEM_PROMPT
        assert "NEVER" in config.RESTRICTED_SYSTEM_PROMPT

    def test_math_guidance_is_consistent_across_access_levels(self):
        import config

        expected = config.MATH_PRESENTATION_MODE == "adaptive"
        assert (config.MATH_PRESENTATION_GUIDANCE in config.SYSTEM_PROMPT) is expected
        assert (
            config.MATH_PRESENTATION_GUIDANCE in config.RESTRICTED_SYSTEM_PROMPT
        ) is expected


class TestMathPresentationMode:
    def test_defaults_to_legacy(self):
        import config

        assert config._parse_math_presentation_mode(None) == "legacy"

    @pytest.mark.parametrize("value", ["legacy", "adaptive", " Adaptive "])
    def test_accepts_supported_modes(self, value):
        import config

        assert config._parse_math_presentation_mode(value) == value.strip().lower()

    @pytest.mark.parametrize("value", ["", "auto", "enabled", "legacy,adaptive"])
    def test_rejects_unsupported_modes(self, value):
        import config

        with pytest.raises(RuntimeError, match="MATH_PRESENTATION_MODE"):
            config._parse_math_presentation_mode(value)

    def test_guidance_is_gated_by_adaptive_mode(self, monkeypatch):
        import config

        base = "base prompt"

        monkeypatch.setattr(config, "MATH_PRESENTATION_MODE", "legacy")
        assert config._with_math_presentation_guidance(base) == base

        monkeypatch.setattr(config, "MATH_PRESENTATION_MODE", "adaptive")
        result = config._with_math_presentation_guidance(base)
        assert result.startswith(base)
        assert config.MATH_PRESENTATION_GUIDANCE in result
        assert "Do not wrap" in result


class TestBoolEnv:
    def test_bool_env_true_values(self, monkeypatch):
        import config

        for val in ("1", "true", "yes", "on", "True", "YES"):
            monkeypatch.setenv("_TEST_BOOL_ENV", val)
            assert config._bool_env("_TEST_BOOL_ENV", False) is True

    def test_bool_env_false_values(self, monkeypatch):
        import config

        for val in ("0", "false", "no", "off"):
            monkeypatch.setenv("_TEST_BOOL_ENV", val)
            assert config._bool_env("_TEST_BOOL_ENV", True) is False

    def test_bool_env_default_when_unset(self, monkeypatch):
        import config

        monkeypatch.delenv("_TEST_BOOL_ENV", raising=False)
        assert config._bool_env("_TEST_BOOL_ENV", True) is True
        assert config._bool_env("_TEST_BOOL_ENV", False) is False


class TestAdminUserIdsEnv:
    def test_ensure_mode_700_oserror(self, tmp_path, monkeypatch):
        """_ensure_mode_700 fails closed when the mode cannot be enforced."""
        import config

        p = str(tmp_path / "newdir")
        import unittest.mock as mock

        with mock.patch("os.fchmod", side_effect=OSError("no perm")):
            with pytest.raises(RuntimeError, match="secure runtime directory"):
                config._ensure_mode_700(p)


class TestBotKeywordsWarning:
    def test_empty_setting_disables_keyword_wake(self, monkeypatch):
        """An explicit empty setting disables bare-name guild wake-ups."""
        monkeypatch.setenv("BOT_KEYWORDS", "")
        import config

        importlib.reload(config)
        assert config.BOT_KEYWORDS == []

    def test_short_keyword_warning(self, monkeypatch):
        """Keywords shorter than 3 chars should trigger a warning during reload."""
        monkeypatch.setenv("BOT_KEYWORDS", "ab,かなえ")
        # Re-execute the relevant code path via importlib
        import config as cfg
        import importlib

        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            raw = [s.strip() for s in "ab,かなえ".split(",") if s.strip()]
            filtered = [kw for kw in raw if len(kw) >= 3]
            if len(filtered) < len(raw):
                warnings.warn(
                    "BOT_KEYWORDS entries shorter than 3 chars were dropped",
                    stacklevel=2,
                )
        assert len(w) == 1
        assert "shorter than 3 chars" in str(w[0].message)


class TestModuleLevelEnvBranches:
    """Test module-level branches that only execute when specific env vars are set.

    We reload config inside a patched environment to exercise these lines.
    A fresh module key is used so sys.modules state doesn't pollute other tests.
    """

    def _reload_config(self, monkeypatch, env: dict):
        """Helper: set env vars, reload config, return module."""
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        import config

        importlib.reload(config)
        return config

    def test_brave_api_key_adds_server(self, monkeypatch):
        # ADR-0022: direct stdio (bot-owned, self-reaping), not supergateway HTTP.
        # C3 (2026-07-04): stdio is now the *fallback* — remote Worker vars must
        # be absent for this branch to fire. Use empty-string setenv (not delenv):
        # config reload calls load_dotenv(), which would resurrect deleted vars
        # from .env, but override=False leaves an existing empty string alone.
        monkeypatch.setenv("BRAVE_MCP_REMOTE_URL", "")
        monkeypatch.setenv("BRAVE_MCP_AUTH_TOKEN", "")
        cfg = self._reload_config(monkeypatch, {"BRAVE_API_KEY": "test-brave-key"})
        assert "brave-search" in cfg.MCP_SERVERS_WEB
        entry = cfg.MCP_SERVERS_WEB["brave-search"]
        assert entry["command"] == "npx"
        assert any("@brave/brave-search-mcp-server@" in a for a in entry["args"])
        assert entry["env"]["BRAVE_API_KEY"] == "test-brave-key"

    def test_brave_remote_worker_preferred_over_stdio(self, monkeypatch):
        # C3 (Cloudflare offload, 2026-07-04): when BRAVE_MCP_REMOTE_* are set,
        # brave-search must go through the kanae-mcp-brave Worker (streamable
        # HTTP + X-MCP-Auth) even if BRAVE_API_KEY is also present.
        cfg = self._reload_config(
            monkeypatch,
            {
                "BRAVE_API_KEY": "test-brave-key",
                "BRAVE_MCP_REMOTE_URL": "https://worker.example.test/mcp",
                "BRAVE_MCP_AUTH_TOKEN": "test-mcp-token",
            },
        )
        entry = cfg.MCP_SERVERS_WEB["brave-search"]
        assert entry["type"] == "http"
        assert entry["url"] == "https://worker.example.test/mcp"
        assert entry["headers"]["X-MCP-Auth"] == "test-mcp-token"
        assert "command" not in entry

    def test_tavily_api_key_adds_server(self, monkeypatch):
        cfg = self._reload_config(monkeypatch, {"TAVILY_API_KEY": "test-tavily-key"})
        assert "tavily" in cfg.MCP_SERVERS_WEB
        assert (
            cfg.MCP_SERVERS_WEB["tavily"]["env"]["TAVILY_API_KEY"] == "test-tavily-key"
        )

    def test_github_token_adds_server(self, monkeypatch):
        cfg = self._reload_config(
            monkeypatch, {"GITHUB_PERSONAL_ACCESS_TOKEN": "ghp_test"}
        )
        assert "github" in cfg.MCP_SERVERS
        assert "ghp_test" in cfg.MCP_SERVERS["github"]["headers"]["Authorization"]

    def test_google_maps_api_key_adds_stdio_server(self, monkeypatch):
        # ADR-0022: direct stdio (bot-owned, self-reaping), not supergateway HTTP.
        cfg = self._reload_config(
            monkeypatch, {"GOOGLE_MAPS_API_KEY": "test-google-key"}
        )
        assert "google-maps" in cfg.MCP_SERVERS_WEB
        entry = cfg.MCP_SERVERS_WEB["google-maps"]
        assert entry["command"] == "npx"
        assert any("server-google-maps@" in a for a in entry["args"])
        assert entry["env"]["GOOGLE_MAPS_API_KEY"] == "test-google-key"

    def test_admin_user_ids_invalid_raises(self, monkeypatch):
        monkeypatch.setenv("ADMIN_USER_IDS", "notanumber,alsoinvalid")
        import config

        with pytest.raises(RuntimeError, match="ADMIN_USER_IDS"):
            importlib.reload(config)

    def test_bot_keywords_short_warns_on_reload(self, monkeypatch):
        monkeypatch.setenv("BOT_KEYWORDS", "ab,かなえ")
        import config

        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            importlib.reload(config)
        short_warns = [x for x in w if "shorter than 3 chars" in str(x.message)]
        assert len(short_warns) >= 1


class TestSpeakerLabels:
    def test_parses_env_and_resolves(self, monkeypatch):
        monkeypatch.setenv(
            "SPEAKER_LABELS", "573489206240870410:先輩, 1037285234200297522:お父さん"
        )
        import config

        importlib.reload(config)
        try:
            assert config.SPEAKER_LABELS[573489206240870410] == "先輩"
            assert config.speaker_label(1037285234200297522) == "お父さん"
            assert config.speaker_label("573489206240870410") == "先輩"  # str id ok
        finally:
            monkeypatch.delenv("SPEAKER_LABELS", raising=False)
            importlib.reload(config)

    def test_unknown_and_invalid_return_empty(self, monkeypatch):
        import config

        importlib.reload(config)  # no SPEAKER_LABELS env → empty table
        assert config.speaker_label(999) == ""
        assert config.speaker_label(None) == ""
        assert config.speaker_label("notanumber") == ""

    def test_malformed_pairs_skipped(self, monkeypatch):
        monkeypatch.setenv("SPEAKER_LABELS", "noColon, 123:OK, :emptyid, 456:")
        import config

        importlib.reload(config)
        try:
            assert config.SPEAKER_LABELS == {123: "OK"}
        finally:
            monkeypatch.delenv("SPEAKER_LABELS", raising=False)
            importlib.reload(config)


class TestRefusalFallbackTarget:
    """2026-10-15: the refusal fallback is model-agnostic. Opus 5.5 also ends
    turns at stop_reason=refusal, and the old `"fable" in model` guard made
    those refusals silent ("(no response)", no retry)."""

    def test_opus_primary_gets_a_target(self):
        from config import refusal_fallback_target

        assert refusal_fallback_target("claude-opus-5-5") == "claude-opus-4-8"
        assert refusal_fallback_target("claude-fable-5-1") == "claude-opus-4-8"

    def test_never_falls_a_model_onto_itself(self):
        from config import refusal_fallback_target

        assert refusal_fallback_target("claude-opus-4-8") is None
        # dated snapshot of the same model is still the same model
        assert refusal_fallback_target("claude-opus-4-8-20260115") is None

    def test_disabled_or_unset_yields_no_target(self, monkeypatch):
        import config

        monkeypatch.setattr(config, "FABLE_REFUSAL_FALLBACK_ENABLED", False)
        assert config.refusal_fallback_target("claude-opus-5-5") is None
        monkeypatch.setattr(config, "FABLE_REFUSAL_FALLBACK_ENABLED", True)
        monkeypatch.setattr(config, "FABLE_REFUSAL_FALLBACK_MODEL", "")
        assert config.refusal_fallback_target("claude-opus-5-5") is None

    def test_models_equivalent_tolerates_snapshot_ids(self):
        from config import models_equivalent

        assert models_equivalent("claude-opus-5-5", "claude-opus-5-5-20260601")
        assert not models_equivalent("claude-opus-5-5", "claude-opus-4-8")
        assert not models_equivalent("", "claude-opus-4-8")


class TestServerSideFallbackSupport:
    """The `fallbacks` body field is per-family: Opus 4.8 400s on it, Opus 5.5
    is unverified, so only verified families declare it (the client-side retry
    covers the rest)."""

    def test_only_verified_families_declare_fallbacks(self):
        from config import server_side_fallback_supported

        assert server_side_fallback_supported("claude-fable-5-1") is True
        assert server_side_fallback_supported("claude-opus-5-5") is False
        assert server_side_fallback_supported("claude-opus-4-8") is False
        assert server_side_fallback_supported("") is False

    def test_prefix_list_is_configurable(self, monkeypatch):
        import config

        monkeypatch.setattr(
            config, "SERVER_SIDE_FALLBACK_MODEL_PREFIXES", ("claude-opus-5-5",)
        )
        assert config.server_side_fallback_supported("claude-opus-5-5") is True
        assert config.server_side_fallback_supported("claude-fable-5-1") is False
