"""Issue #121: background failures log their message, and repeats are counted."""
import logging
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from services.failure_log import RepeatedFailureLog, describe_exc

SIGNATURE_DRIFT = TypeError("retry_batch() got an unexpected keyword argument 'deterministic'")


def test_describe_exc_keeps_message_redacts_and_bounds():
    assert describe_exc(SIGNATURE_DRIFT) == (
        "TypeError: retry_batch() got an unexpected keyword argument 'deterministic'")
    assert describe_exc(RuntimeError()) == "RuntimeError"
    leaked = describe_exc(RuntimeError("upstream said\n  api_key=sk-live-123 Authorization: Bearer abc"))
    assert "sk-live-123" not in leaked and "abc" not in leaked and "\n" not in leaked
    assert len(describe_exc(ValueError("x" * 5000))) == 300


def test_repeated_failure_logs_traceback_once_then_counts(caplog):
    now = [0.0]
    tracker = RepeatedFailureLog(logging.getLogger("t121"), "Thing", summary_interval_s=60,
                                 clock=lambda: now[0])
    with caplog.at_level(logging.INFO, logger="t121"):
        for _ in range(5):
            tracker.failure(SIGNATURE_DRIFT, "channel=1")
            now[0] += 10
        assert len(caplog.records) == 1
        first = caplog.records[0]
        assert first.levelno == logging.WARNING and first.exc_info
        assert "unexpected keyword argument 'deterministic'" in first.getMessage()
        assert "channel=1" in first.getMessage()
        now[0] += 60
        tracker.failure(SIGNATURE_DRIFT)
        summary = caplog.records[-1]
        assert not summary.exc_info and "5 more time(s)" in summary.getMessage()
        tracker.failure(OSError("disk full"))  # a new kind gets its own traceback
        assert caplog.records[-1].exc_info and "OSError: disk full" in caplog.records[-1].getMessage()
        tracker.success()
        assert caplog.records[-1].levelno == logging.INFO
        assert "recovered after 7 failure(s)" in caplog.records[-1].getMessage()
        count = len(caplog.records)
        tracker.success()
        assert len(caplog.records) == count  # nothing to report without a streak


class FakeBatch:
    """Just enough of llm_mem0.batch for one failed _drain_alpha_owner pass."""

    def __init__(self, retry_error=None, deadletter_error=None):
        self.retry_error, self.deadletter_error = retry_error, deadletter_error
        self.lease = NS(batch_id="b1", user_id="a", turns=[], retry_count=0, deterministic_failures=0)
        self.claimed = False

    def claim_batch(self, state_dir, channel_id, *, user_id):
        if self.claimed:
            return None
        self.claimed = True
        return self.lease

    def renew_batch(self, *a, **k):
        return True

    def has_ready_batch(self, *a, **k):
        return False

    def retry_batch(self, *a, **k):
        if self.retry_error:
            raise self.retry_error
        return True

    def deadletter_batch(self, *a, **k):
        if self.deadletter_error:
            raise self.deadletter_error
        return True


@pytest.fixture
def recorder(monkeypatch):
    import bot_record
    for name in ("_RETRY_PERSIST_FAILURES", "_DEADLETTER_PERSIST_FAILURES", "_INGEST_FAILURES"):
        monkeypatch.setattr(bot_record, name, RepeatedFailureLog(bot_record.log, getattr(bot_record, name)._what))
    return bot_record


@pytest.mark.asyncio
async def test_retry_persistence_failure_logs_the_message(recorder, tmp_path, caplog):
    batch = FakeBatch(retry_error=SIGNATURE_DRIFT)
    provider = AsyncMock(return_value={"status": "error", "error": "projection_incomplete"})
    with caplog.at_level(logging.WARNING, logger="bot_record"):
        await recorder._drain_alpha_owner(batch=batch, state_dir=tmp_path, channel_id=1,
                                          user_id="a", add_memories=provider)
    (record,) = [r for r in caplog.records if "retry persistence" in r.getMessage()]
    assert "unexpected keyword argument 'deterministic'" in record.getMessage()
    assert "batch_id=b1" in record.getMessage() and record.exc_info


@pytest.mark.asyncio
async def test_ingest_exception_is_described_not_just_typed(recorder, tmp_path, caplog):
    batch = FakeBatch()
    retried = []
    batch.retry_batch = lambda state_dir, lease, error, **k: retried.append(error) or True
    provider = AsyncMock(side_effect=ValueError("memory subject user_id is required"))
    with caplog.at_level(logging.WARNING, logger="bot_record"):
        await recorder._drain_alpha_owner(batch=batch, state_dir=tmp_path, channel_id=1,
                                          user_id="a", add_memories=provider)
    assert retried == ["ValueError: memory subject user_id is required"]  # persisted last_error
    (record,) = [r for r in caplog.records if "batch ingest failed" in r.getMessage()]
    assert record.exc_info


@pytest.mark.asyncio
async def test_deadletter_persistence_failure_logs_the_message(recorder, tmp_path, caplog, monkeypatch):
    monkeypatch.setattr(recorder, "MEM0_BATCH_MAX_DETERMINISTIC_FAILURES", 1)
    batch = FakeBatch(deadletter_error=PermissionError("[Errno 13] Permission denied: 'x.jsonl'"))
    provider = AsyncMock(return_value={"status": "error", "error": "invalid_extraction_schema"})
    with caplog.at_level(logging.WARNING, logger="bot_record"):
        await recorder._drain_alpha_owner(batch=batch, state_dir=tmp_path, channel_id=1,
                                          user_id="a", add_memories=provider)
    (record,) = [r for r in caplog.records if "dead-letter persistence" in r.getMessage()]
    assert "Permission denied" in record.getMessage()


@pytest.mark.asyncio
async def test_history_injection_failure_warns_once_and_continues(caplog, monkeypatch):
    from bot_pipeline import prompt
    monkeypatch.setattr(prompt, "_HISTORY_INJECTION_FAILURES",
                        RepeatedFailureLog(prompt.log, prompt._HISTORY_INJECTION_FAILURES._what))

    def load_history_channel(channel_id):
        raise ValueError("history row is not valid JSON")

    parts, breakdown = ["base"], {}
    with caplog.at_level(logging.WARNING, logger=prompt.log.name):
        await prompt._inject_recent_history(parts=parts, breakdown=breakdown, channel_id=7,
                                            load_history_channel=load_history_channel)
    assert parts == ["base"] and breakdown == {}
    (record,) = caplog.records
    assert record.levelno == logging.WARNING and record.exc_info
    assert "history row is not valid JSON" in record.getMessage() and "channel=7" in record.getMessage()
