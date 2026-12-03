"""Regression for #111: replies never carry an auto-verifier footer.

The deliberate verifier and chat judge-lite appended
``-# ⚠️ 自動検証で N 件の未解決指摘があります`` after the reply had already been
sent (#109, #110). Both were removed; a long, tool-backed reply must go out
exactly as the model wrote it on either tier.
"""
from __future__ import annotations

import importlib.util
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.codex_app_server import entry
from services.codex_app_server.session import CodexTurnResult

FOOTER = "自動検証で"


def test_verifier_module_is_gone():
    assert importlib.util.find_spec("services.claude_api.verifier") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("tier", ["chat", "deliberate"])
async def test_tool_backed_long_reply_has_no_verifier_footer(monkeypatch, tier):
    import config

    monkeypatch.setenv("BOT_AUX_LLM_PROVIDER", "codex")
    monkeypatch.setattr(config, "DELIB_PLANNER_ENABLED", False)
    monkeypatch.setattr(entry, "CODEX_APP_SERVER_ENABLED", True)
    monkeypatch.setattr(entry, "append_jsonl", lambda *_args, **_kwargs: None)
    evidence = SimpleNamespace(add=AsyncMock(), next_seq=lambda: 1, records=[object()])
    monkeypatch.setattr("services.claude_api.evidence.new_index", lambda _: evidence)
    reply = "IPO 価格は 83 ドルでした。" * 100  # long and tool-backed: judge-lite's old trigger
    run_task = AsyncMock(side_effect=AssertionError("no review turn expected"))
    monkeypatch.setattr("services.codex_app_server.auxiliary.run_task", run_task)

    async def run_turn(_channel, _user, _prompt, **kwargs):
        await kwargs["tool_result_callback"]("Bash", {}, "ok", False)
        return CodexTurnResult(reply, "thread-1", "turn-1", "gpt-6-astra", "openai", False)

    manager = SimpleNamespace(
        has_thread=lambda *_: False, has_live_session=lambda *_: False, run_turn=run_turn,
    )
    monkeypatch.setattr(entry, "get_manager", lambda: manager)
    sent: list[str] = []

    async def incremental(text):
        sent.append(text)

    text, _session, _resumed = await entry.call_with_tools(
        "task", 10, {}, user_id=20, tier=tier, incremental_text_callback=incremental,
    )
    assert text == reply
    assert FOOTER not in text
    assert all(FOOTER not in chunk for chunk in sent)
    run_task.assert_not_awaited()
