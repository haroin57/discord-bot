"""Issue #115: provider errors stay transient instead of becoming poison batches.

A 429 used to be swallowed by BotOAuthBackend.complete into ``""``, which the
extractor reported as ``truncated_extraction`` (deterministic since #103), so
five rate-limited attempts dead-lettered a healthy batch.
"""
import asyncio
import json
import os
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import anthropic
import httpx
import pytest

pytestmark = pytest.mark.skipif(os.environ.get("MEM0_ALPHA_ENABLED") != "1", reason="alpha-only lane")


@pytest.fixture(scope="module", autouse=True)
def alpha_bootstrap():
    import services.mem0 as package
    return package


def rate_limit(headers=None):
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    response = httpx.Response(429, headers=headers or {}, request=request)
    return anthropic.RateLimitError("Error code: 429 - rate_limit_error", response=response, body=None)


class Memory:
    """Store stub: extraction fails before anything is written."""

    def add(self, *args, **kwargs):
        raise AssertionError("nothing may be stored when extraction failed")

    def get_all(self, **kwargs):
        return {"results": []}


@pytest.fixture
def modules(monkeypatch, tmp_path):
    from llm_mem0 import batch as alpha_batch, extract, ingest, search
    monkeypatch.setenv("LLM_MEM0_STATE_DIR", str(tmp_path))
    for key, value in {"MEM0_GATE_ENABLED": "true", "MEM0_EXTRACT_MAX_ATTEMPTS": "2",
                       "MEM0_RELATION_EXTRACT_ENABLED": "false"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(ingest, "_INSERT_TASKS", {})
    monkeypatch.setattr(ingest, "_index_side_stores", AsyncMock())
    monkeypatch.setattr(ingest, "_get_mem0", lambda: Memory())
    monkeypatch.setattr(extract, "_format_known_entities", lambda *_: "")
    monkeypatch.setattr(search, "invalidate_core_cache", Mock())
    return NS(extract=extract, ingest=ingest, batch=alpha_batch)


def backend_for(monkeypatch, modules, *outcomes):
    backend = NS(complete=AsyncMock(side_effect=list(outcomes)))
    monkeypatch.setattr(modules.extract, "get_auth_backend", lambda: backend)
    return backend


# --- retry_after_hint -------------------------------------------------------

def test_retry_after_hint_reads_provider_headers():
    from llm_mem0.llm import RATE_LIMIT_FALLBACK_S, retry_after_hint
    assert retry_after_hint(rate_limit({"retry-after": "12"})) == 12.0
    assert retry_after_hint(rate_limit({"retry-after-ms": "1500", "retry-after": "9"})) == 1.5
    assert retry_after_hint(rate_limit({"retry-after": "Wed, 21 Oct 2015 07:28:00 GMT"})) == RATE_LIMIT_FALLBACK_S
    assert retry_after_hint(rate_limit({"retry-after": "junk"})) == RATE_LIMIT_FALLBACK_S
    assert retry_after_hint(rate_limit()) == RATE_LIMIT_FALLBACK_S
    assert retry_after_hint(rate_limit({"retry-after": "999999"})) == 3600.0
    assert retry_after_hint(TimeoutError()) is None
    assert retry_after_hint(NS(status_code=500, response=NS(headers={}))) is None
    assert retry_after_hint(NS(status_code=529, response=NS(headers={"retry-after": "4"}))) == 4.0


# --- BotOAuthBackend.complete -------------------------------------------------

@pytest.mark.asyncio
async def test_bot_backend_reraises_provider_errors(monkeypatch):
    from services.mem0 import auth_backend, cli_compat
    from services.mem0 import client as client_mod
    monkeypatch.setattr(client_mod, "get_anthropic_client", AsyncMock(return_value=NS(messages=object())))
    monkeypatch.setattr(cli_compat, "cli_messages_create", AsyncMock(side_effect=rate_limit({"retry-after": "7"})))
    with pytest.raises(anthropic.RateLimitError):
        await auth_backend.BotOAuthBackend().complete(system="s", user_message="u", model="m", max_tokens=9)


@pytest.mark.asyncio
async def test_bot_backend_without_client_raises(monkeypatch):
    from services.mem0 import auth_backend
    from services.mem0 import client as client_mod
    monkeypatch.setattr(client_mod, "get_anthropic_client", AsyncMock(return_value=None))
    with pytest.raises(auth_backend.Mem0LLMUnavailableError):
        await auth_backend.BotOAuthBackend().complete(system="s", user_message="u", model="m", max_tokens=9)


@pytest.mark.asyncio
async def test_bot_backend_never_converts_cancellation(monkeypatch):
    from services.mem0 import auth_backend, cli_compat
    from services.mem0 import client as client_mod
    monkeypatch.setattr(client_mod, "get_anthropic_client", AsyncMock(return_value=NS(messages=object())))
    monkeypatch.setattr(cli_compat, "cli_messages_create", AsyncMock(side_effect=asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        await auth_backend.BotOAuthBackend().complete(system="s", user_message="u", model="m", max_tokens=9)


@pytest.mark.asyncio
async def test_fail_open_helpers_still_fail_open_on_rate_limit(monkeypatch):
    from llm_mem0 import auth, dedup
    monkeypatch.setattr(auth, "get_auth_backend", lambda: NS(complete=AsyncMock(side_effect=rate_limit())))
    assert await dedup.judge_fact_relation("A", "B") == "different"


# --- extraction classification ------------------------------------------------

@pytest.mark.asyncio
async def test_rate_limit_is_transport_error_with_retry_after(modules, monkeypatch):
    import bot_record
    backend = backend_for(monkeypatch, modules, rate_limit({"retry-after": "42"}), json.dumps({"facts": []}))
    result = await modules.extract.extract_full_signals("体重は58kg", "")
    assert result["status"] == "error" and result["retryable"] is True
    assert result["error"] == "extract_transport:RateLimitError"
    assert result["retry_after"] == 42.0
    assert backend.complete.await_count == 1  # no immediate re-ask while rate limited
    assert bot_record._classify_provider_failure(result) == "transient"


@pytest.mark.asyncio
async def test_empty_completion_is_transient_not_truncated(modules, monkeypatch):
    import bot_record
    backend_for(monkeypatch, modules, "", "```json\n```")
    result = await modules.extract.extract_full_signals("体重は58kg", "")
    assert result["status"] == "error" and result["error"] == "empty_completion"
    assert "retry_after" not in result
    assert bot_record._classify_provider_failure(result) == "transient"


@pytest.mark.asyncio
async def test_really_truncated_json_stays_deterministic(modules, monkeypatch):
    import bot_record
    backend_for(monkeypatch, modules, '{"facts": [{"text": "a"', '{"facts": [{"text": "a"')
    result = await modules.extract.extract_full_signals("体重は58kg", "")
    assert result["status"] == "error" and result["error"] == "truncated_extraction"
    assert bot_record._classify_provider_failure(result) == "deterministic"


# --- extract -> add_memories -> _drain_alpha_owner ----------------------------

@pytest.mark.asyncio
async def test_rate_limited_batch_is_transient_and_honours_retry_after(modules, monkeypatch, tmp_path, caplog):
    import bot_record
    now = [1000.0]
    monkeypatch.setattr(modules.batch.time, "time", lambda: now[0])
    # The real bot backend, with only the Anthropic SDK call faked.
    from services.mem0 import auth_backend, cli_compat
    from services.mem0 import client as client_mod
    monkeypatch.setattr(client_mod, "get_anthropic_client", AsyncMock(return_value=NS(messages=object())))
    monkeypatch.setattr(cli_compat, "cli_messages_create",
                        AsyncMock(side_effect=rate_limit({"retry-after": "90"})))
    monkeypatch.setattr(modules.extract, "get_auth_backend", auth_backend.BotOAuthBackend)
    modules.batch.append_turn(tmp_path, 1, "体重は58kg", "", user_id="a", author_id="a",
                              message_id="111", force_flush=True)
    for attempt in range(1, 7):  # past MEM0_BATCH_MAX_DETERMINISTIC_FAILURES (5)
        completed = await bot_record._drain_alpha_owner(
            batch=modules.batch, state_dir=tmp_path, channel_id=1, user_id="a",
            add_memories=modules.ingest.add_memories)  # foreground: base backoff 0
        assert completed == 0
        (pending,) = modules.batch._load_raw(tmp_path, 1)["inflight"].values()
        assert pending["retry_count"] == attempt
        assert "deterministic_failures" not in pending
        assert pending["next_retry_at"] == now[0] + 90
        assert "extract_transport:RateLimitError" in pending["last_error"]
        # The batch is not offered again before Retry-After has elapsed.
        assert modules.batch.claim_batch(tmp_path, 1, user_id="a") is None
        now[0] += 91
    assert not (tmp_path / "mem0_batch_deadletter").exists()
    retained = [r.getMessage() for r in caplog.records if "retained for retry" in r.getMessage()]
    assert retained and "kind=transient" in retained[-1] and "retry_after=90s" in retained[-1]


def test_retry_floor_is_capped_and_ignored_after_progress(tmp_path, monkeypatch):
    from llm_mem0 import batch
    now = [1000.0]
    monkeypatch.setattr(batch.time, "time", lambda: now[0])
    batch.append_turn(tmp_path, 1, "x", "", user_id="a", force_flush=True)
    lease = batch.claim_batch(tmp_path, 1, user_id="a")
    assert batch.retry_batch(tmp_path, lease, "e", delay_seconds=1, max_delay_seconds=60,
                             min_delay_seconds=3600)
    (pending,) = batch._load_raw(tmp_path, 1)["inflight"].values()
    assert pending["next_retry_at"] == now[0] + 60
    now[0] += 61
    lease = batch.claim_batch(tmp_path, 1, user_id="a")
    assert batch.retry_batch(tmp_path, lease, "e", made_progress=True, min_delay_seconds=30)
    (pending,) = batch._load_raw(tmp_path, 1)["inflight"].values()
    assert pending["next_retry_at"] == now[0]
    with pytest.raises(ValueError):
        batch.retry_batch(tmp_path, lease, "e", min_delay_seconds=float("nan"))
