"""Issue #103: poison batches are dead-lettered instead of retried forever."""
import json
import logging
import os
from unittest.mock import AsyncMock

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("MEM0_ALPHA_ENABLED") != "1", reason="alpha-only lane")

UNGROUNDED = {"status": "error", "error": "invalid_or_ungrounded_facts", "retryable": True,
              "results": [], "failed": 0}
SCHEMA = {"status": "error", "error": "invalid_extraction_schema", "retryable": True}
TRANSIENT = {"status": "error", "error": "projection_incomplete", "retryable": True}


@pytest.fixture(scope="module", autouse=True)
def alpha_bootstrap():
    import services.mem0 as package
    return package


@pytest.fixture
def batch():
    from services.mem0 import batch
    return batch


@pytest.fixture
def clock(batch, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(batch.time, "time", lambda: now[0])
    return now


@pytest.fixture
def recorder():
    import bot_record
    return bot_record


async def tick(recorder, tmp_path, provider, clock):
    clock[0] += 5  # past the (1s-capped) backoff
    return await recorder.recover_alpha_batches_once(
        add_memories=provider, allowed_user_ids={"a"}, state_dir=tmp_path,
        retry_base_seconds=1, retry_max_seconds=1)


def inflight(batch, tmp_path):
    return list(batch._load_raw(tmp_path, 1)["inflight"].values())


def parked(tmp_path):
    path = tmp_path / "mem0_batch_deadletter" / "1.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_classification(recorder):
    classify = recorder._classify_provider_failure
    assert classify(UNGROUNDED) == "deterministic"
    assert classify(SCHEMA) == "deterministic"
    assert classify({"status": "partial", "error": "projection_incomplete;truncated_extraction"}) == "deterministic"
    assert classify({"status": "error", "error": "x", "retryable": False}) == "deterministic"
    assert classify(TRANSIENT) == "transient"
    assert classify({"status": "error", "error": "extract_transport:TimeoutError"}) == "transient"
    assert classify(None) == "transient"
    assert recorder.MEM0_BATCH_MAX_DETERMINISTIC_FAILURES == 5
    assert recorder.MEM0_BATCH_MAX_RETRIES == 100


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [UNGROUNDED, SCHEMA])
async def test_deterministic_failure_dead_lettered_after_n(tmp_path, batch, clock, recorder,
                                                          caplog, failure):
    batch.append_turn(tmp_path, 1, "poison", "reply", user_id="a", author_id="a",
                      message_id="111", force_flush=True)
    provider = AsyncMock(return_value=failure)
    with caplog.at_level(logging.WARNING, logger="bot_record"):
        for attempt in range(1, 5):
            await tick(recorder, tmp_path, provider, clock)
            (pending,) = inflight(batch, tmp_path)
            assert pending["deterministic_failures"] == attempt
        assert parked(tmp_path) == []
        await tick(recorder, tmp_path, provider, clock)
    assert provider.await_count == 5
    assert inflight(batch, tmp_path) == []
    (record,) = parked(tmp_path)
    assert record["user_id"] == "a" and record["kind"] == "deterministic"
    assert record["retry_count"] == 5 and record["turns"][0]["user"] == "poison"
    assert record["batch_id"] == provider.await_args.kwargs["metadata"]["batch_id"]
    assert failure["error"] in record["error"]
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    message = errors[0].getMessage()
    for part in ("channel=1", f"batch_id={record['batch_id']}", "user_id=a",
                 "reason=deterministic failure x5", "retry_count=5"):
        assert part in message
    retained = [r.getMessage() for r in caplog.records if "retained for retry" in r.getMessage()]
    assert len(retained) == 4
    assert "kind=deterministic" in retained[-1] and "retry_count=4" in retained[-1]


@pytest.mark.asyncio
async def test_later_turns_flow_after_dead_letter(tmp_path, batch, clock, recorder):
    batch.append_turn(tmp_path, 1, "poison", "", user_id="a", message_id="111", force_flush=True)
    provider = AsyncMock(return_value=UNGROUNDED)
    for _ in range(5):
        await tick(recorder, tmp_path, provider, clock)
    poison_id = parked(tmp_path)[0]["batch_id"]
    # A redelivered poison message cannot resurrect the parked batch...
    batch.append_turn(tmp_path, 1, "poison", "", user_id="a", message_id="111", force_flush=True)
    assert batch.batch_status(tmp_path, 1)["pending_turns"] == 0
    # ...while a new turn is ingested normally.
    batch.append_turn(tmp_path, 1, "fresh", "", user_id="a", message_id="222", force_flush=True)
    provider.return_value = {"status": "ok"}
    assert (await tick(recorder, tmp_path, provider, clock))["completed"] == 1
    kwargs = provider.await_args.kwargs
    assert kwargs["metadata"]["batch_id"] != poison_id
    assert kwargs["messages"][0]["content"] == "fresh"


@pytest.mark.asyncio
async def test_transient_failure_keeps_retrying_with_backoff(tmp_path, batch, clock, recorder, caplog):
    batch.append_turn(tmp_path, 1, "input", "", user_id="a", force_flush=True)
    provider = AsyncMock(return_value=TRANSIENT)
    with caplog.at_level(logging.WARNING, logger="bot_record"):
        for _ in range(12):
            await tick(recorder, tmp_path, provider, clock)
    (pending,) = inflight(batch, tmp_path)
    assert pending["retry_count"] == 12 and "deterministic_failures" not in pending
    assert pending["next_retry_at"] > clock[0]
    assert parked(tmp_path) == []
    last = [r.getMessage() for r in caplog.records if "retained for retry" in r.getMessage()][-1]
    assert "kind=transient" in last and "retry_count=12" in last
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.asyncio
async def test_transient_failures_do_not_count_toward_deterministic_limit(tmp_path, batch, clock, recorder):
    batch.append_turn(tmp_path, 1, "input", "", user_id="a", force_flush=True)
    provider = AsyncMock(side_effect=[UNGROUNDED, TRANSIENT] * 4)
    for _ in range(8):
        await tick(recorder, tmp_path, provider, clock)
    (pending,) = inflight(batch, tmp_path)
    assert pending["deterministic_failures"] == 4 and pending["retry_count"] == 8
    assert parked(tmp_path) == []


@pytest.mark.asyncio
async def test_global_cap_dead_letters_any_error(tmp_path, batch, clock, recorder, monkeypatch, caplog):
    monkeypatch.setattr(recorder, "MEM0_BATCH_MAX_RETRIES", 4)
    batch.append_turn(tmp_path, 1, "input", "", user_id="a", force_flush=True)
    provider = AsyncMock(return_value=TRANSIENT)
    with caplog.at_level(logging.WARNING, logger="bot_record"):
        for _ in range(4):
            await tick(recorder, tmp_path, provider, clock)
    assert inflight(batch, tmp_path) == []
    (record,) = parked(tmp_path)
    assert record["kind"] == "transient" and record["retry_count"] == 4
    assert "retry cap reached" in record["error"]
    assert any(r.levelno == logging.ERROR and "retry cap reached" in r.getMessage()
               for r in caplog.records)


@pytest.mark.asyncio
async def test_already_stuck_batch_is_capped_or_acknowledged(tmp_path, batch, clock, recorder):
    # Batches stuck before this fix carry retry_count up to ~725.
    for channel in (1, 2):
        batch.append_turn(tmp_path, channel, "old", "", user_id="a", force_flush=True)
        lease = batch.claim_batch(tmp_path, channel, user_id="a")
        assert batch.retry_batch(tmp_path, lease, "old failure")
        data = batch._load_raw(tmp_path, channel)
        next(iter(data["inflight"].values()))["retry_count"] = 725
        batch._save_raw(tmp_path, channel, data)
    clock[0] += 5

    async def provider(**kwargs):
        return TRANSIENT if kwargs["metadata"]["channel_id"] == "1" else {"status": "ok"}

    result = await recorder.recover_alpha_batches_once(
        add_memories=provider, allowed_user_ids={"a"}, state_dir=tmp_path, max_batches=2)
    assert result["completed"] == 1
    assert inflight(batch, tmp_path) == [] and parked(tmp_path)[0]["retry_count"] == 726
    assert batch.batch_status(tmp_path, 2)["inflight_batches"] == 0
    assert not (tmp_path / "mem0_batch_deadletter" / "2.jsonl").exists()


@pytest.mark.asyncio
async def test_continuation_progress_is_never_dead_lettered(tmp_path, batch, clock, recorder, monkeypatch):
    monkeypatch.setattr(recorder, "MEM0_BATCH_MAX_RETRIES", 1)
    batch.append_turn(tmp_path, 1, "input", "", user_id="a", force_flush=True)

    async def provider(**kwargs):
        return {"status": "partial", "error": "continuation_required", "next_offset": 2,
                "total_chars": 5, "continuation_id": kwargs["metadata"]["batch_id"]}

    for _ in range(3):
        await tick(recorder, tmp_path, provider, clock)
    (pending,) = inflight(batch, tmp_path)
    assert pending["retry_count"] == 0 and parked(tmp_path) == []


def test_deadletter_requires_current_lease(tmp_path, batch, clock):
    batch.append_turn(tmp_path, 1, "input", "", user_id="a", force_flush=True)
    old = batch.claim_batch(tmp_path, 1, user_id="a", lease_seconds=1)
    clock[0] += 2
    new = batch.claim_batch(tmp_path, 1, user_id="a")
    assert not batch.deadletter_batch(tmp_path, old, "stale")
    assert parked(tmp_path) == [] and len(inflight(batch, tmp_path)) == 1
    assert batch.deadletter_batch(tmp_path, new, "poison", kind="deterministic")
    assert inflight(batch, tmp_path) == [] and parked(tmp_path)[0]["error"] == "poison"
    mode = (tmp_path / "mem0_batch_deadletter" / "1.jsonl").stat().st_mode & 0o777
    assert mode == 0o600


def test_lease_exposes_failure_history_and_stays_positional(tmp_path, batch, clock):
    batch.append_turn(tmp_path, 1, "input", "", user_id="a", force_flush=True)
    lease = batch.claim_batch(tmp_path, 1, user_id="a")
    assert (lease.retry_count, lease.deterministic_failures) == (0, 0)
    assert batch.retry_batch(tmp_path, lease, "x", deterministic=True)
    lease = batch.claim_batch(tmp_path, 1, user_id="a")
    assert (lease.retry_count, lease.deterministic_failures) == (1, 1)
    turns, facts = lease
    assert turns[0]["user"] == "input" and facts == []
    legacy = batch.BatchLease(1, "id", "token", "a", [], [])
    assert legacy.retry_count == 0 and legacy.deterministic_failures == 0
