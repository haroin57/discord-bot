"""Issue #151 A1 / ADR-0074: the mem0 MCP ``add`` queues into a durable outbox
that the bot drains, instead of awaiting extraction inside the tool call."""

from __future__ import annotations

import asyncio
import json
import os
import stat
from unittest.mock import AsyncMock

import pytest

import mcp_mem0_server as _m
from services.mem0 import add_outbox as ob

UID = "111111111111111111"
OTHER_UID = "222222222222222222"
OK_RESULT = {"results": [{"id": "1"}]}


def _job(text: str = "hello", *, request_id: str | None = None, uid: str = UID) -> dict:
    metadata = {"request_id": request_id} if request_id else None
    return {
        "user_id": uid,
        "messages": [{"role": "user", "content": text},
                     {"role": "assistant", "content": "ok"}],
        "metadata": metadata,
        "request_id": request_id,
    }


def _pending(outbox) -> list[str]:
    return sorted(p.name for p in outbox.glob("*.json"))


def _read(path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture
def outbox(tmp_path, monkeypatch):
    monkeypatch.delenv(ob.MAX_JOBS_ENV, raising=False)
    monkeypatch.delenv(ob.MAX_ATTEMPTS_ENV, raising=False)
    return tmp_path / "state" / "mem0_add_outbox"


# ---------------------------------------------------------------------------
# enqueue
# ---------------------------------------------------------------------------


def test_enqueue_writes_one_private_file_atomically(outbox):
    job_id = ob.enqueue(str(outbox), _job())

    path = outbox / f"{job_id}.json"
    assert _pending(outbox) == [path.name]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(outbox.stat().st_mode) == 0o700
    assert not list(outbox.glob("*.tmp")), "temp file left behind"
    record = _read(path)
    assert record["job_id"] == job_id
    assert record["user_id"] == UID
    assert record["messages"][0] == {"role": "user", "content": "hello"}
    assert record["attempts"] == 0


def test_enqueue_dedupes_on_request_id(outbox):
    first = ob.enqueue(str(outbox), _job("a", request_id="evt-1"))
    again = ob.enqueue(str(outbox), _job("a", request_id="evt-1"))
    other = ob.enqueue(str(outbox), _job("a", request_id="evt-2"))

    assert first == again != other
    assert len(_pending(outbox)) == 2


def test_enqueue_dedupes_identical_content_without_request_id(outbox):
    assert ob.enqueue(str(outbox), _job("same")) == ob.enqueue(str(outbox), _job("same"))
    assert ob.enqueue(str(outbox), _job("same")) != ob.enqueue(str(outbox), _job("other"))
    assert len(_pending(outbox)) == 2


def test_request_id_is_scoped_to_the_user(outbox):
    a = ob.enqueue(str(outbox), _job(request_id="evt-1", uid=UID))
    b = ob.enqueue(str(outbox), _job(request_id="evt-1", uid=OTHER_UID))
    assert a != b


def test_enqueue_refuses_beyond_the_bound(outbox, monkeypatch):
    monkeypatch.setenv(ob.MAX_JOBS_ENV, "1")
    first = ob.enqueue(str(outbox), _job("one"))
    with pytest.raises(ob.OutboxFull):
        ob.enqueue(str(outbox), _job("two"))
    # A repeat of a queued job is still a no-op, not a refusal.
    assert ob.enqueue(str(outbox), _job("one")) == first
    assert len(_pending(outbox)) == 1


def test_enqueue_refuses_a_symlinked_outbox(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    with pytest.raises(OSError):
        ob.enqueue(str(link), _job())
    assert not list(real.iterdir())


# ---------------------------------------------------------------------------
# drain
# ---------------------------------------------------------------------------


async def test_drain_success_calls_add_like_the_sync_path_and_deletes(outbox, caplog):
    job = _job("secret fact text", request_id="evt-1")
    ob.enqueue(str(outbox), job)
    add = AsyncMock(return_value=OK_RESULT)

    with caplog.at_level("INFO", logger=ob.__name__):
        assert await ob.drain_once(str(outbox), add) is True

    add.assert_awaited_once_with(job["messages"], user_id=UID, metadata={"request_id": "evt-1"})
    assert _pending(outbox) == []
    assert await ob.drain_once(str(outbox), add) is False
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "outcome=stored(1)" in logged
    assert "secret fact text" not in logged and UID not in logged


async def test_drain_omits_metadata_when_the_sync_path_would(outbox):
    ob.enqueue(str(outbox), _job())
    add = AsyncMock(return_value=OK_RESULT)
    await ob.drain_once(str(outbox), add)
    assert "metadata" not in add.await_args.kwargs


async def test_drain_runs_oldest_first(outbox):
    for text, enqueued_at in (("newer", 100.0), ("older", 50.0)):
        path = outbox / f"{ob.enqueue(str(outbox), _job(text))}.json"
        record = _read(path)
        record["enqueued_at"] = enqueued_at
        path.write_text(json.dumps(record), encoding="utf-8")
    seen = []

    async def add(messages, **_kwargs):
        seen.append(messages[0]["content"])
        return OK_RESULT

    while await ob.drain_once(str(outbox), add):
        pass
    assert seen == ["older", "newer"]


async def test_failure_retries_with_backoff_then_dead_letters(outbox, monkeypatch, caplog):
    monkeypatch.setenv(ob.MAX_ATTEMPTS_ENV, "2")
    job_id = ob.enqueue(str(outbox), _job())
    path = outbox / f"{job_id}.json"
    add = AsyncMock(side_effect=RuntimeError("provider down"))

    assert await ob.drain_once(str(outbox), add) is True
    record = _read(path)
    assert record["attempts"] == 1
    assert record["next_attempt_at"] >= record["last_attempt_at"] + ob.RETRY_BASE_S - 1
    # Not due yet: nothing runs.
    assert await ob.drain_once(str(outbox), add) is False
    assert add.await_count == 1

    with caplog.at_level("WARNING", logger=ob.__name__):
        assert await ob.drain_once(str(outbox), add, now=record["next_attempt_at"] + 1) is True
    assert _pending(outbox) == []
    dead = outbox / ob.DEAD_DIR / f"{job_id}.json"
    assert _read(dead)["attempts"] == 2
    assert stat.S_IMODE(dead.parent.stat().st_mode) == 0o700
    assert any("outcome=dead" in r.getMessage() for r in caplog.records)


async def test_incomplete_result_is_retried(outbox):
    job_id = ob.enqueue(str(outbox), _job())
    add = AsyncMock(return_value=None)  # Mem0 unavailable
    await ob.drain_once(str(outbox), add)
    assert _read(outbox / f"{job_id}.json")["attempts"] == 1
    assert not (outbox / ob.DEAD_DIR).exists()


async def test_deterministic_provider_failure_dead_letters_at_once(outbox):
    job_id = ob.enqueue(str(outbox), _job())
    add = AsyncMock(return_value={"error": "invalid_extraction_schema", "results": []})
    await ob.drain_once(str(outbox), add)
    assert _pending(outbox) == []
    assert (outbox / ob.DEAD_DIR / f"{job_id}.json").exists()


async def test_invalid_job_file_is_dead_lettered(outbox):
    ob.enqueue(str(outbox), _job())
    bad = outbox / ("f" * 32 + ".json")
    bad.write_text("{not json", encoding="utf-8")
    add = AsyncMock(return_value=OK_RESULT)
    while await ob.drain_once(str(outbox), add):
        pass
    assert add.await_count == 1
    assert (outbox / ob.DEAD_DIR / bad.name).exists()


async def test_drain_of_a_missing_outbox_is_idle(tmp_path):
    assert await ob.drain_once(str(tmp_path / "never-created"), AsyncMock()) is False


async def test_restart_retries_the_job_that_was_running(outbox):
    job_id = ob.enqueue(str(outbox), _job())
    started = asyncio.Event()

    async def hanging_add(*_args, **_kwargs):
        started.set()
        await asyncio.Event().wait()

    crashed = asyncio.create_task(ob.drain_worker(str(outbox), hanging_add, poll_s=0.01))
    await asyncio.wait_for(started.wait(), 5)
    crashed.cancel()
    with pytest.raises(asyncio.CancelledError):
        await crashed
    assert _read(outbox / f"{job_id}.json")["attempts"] == 1

    stop = asyncio.Event()
    add = AsyncMock(return_value=OK_RESULT)
    worker = asyncio.create_task(
        ob.drain_worker(str(outbox), add, poll_s=0.01, stop_event=stop))
    for _ in range(500):
        if not _pending(outbox):
            break
        await asyncio.sleep(0.01)
    stop.set()
    await asyncio.wait_for(worker, 5)
    add.assert_awaited_once()
    assert _pending(outbox) == []


# ---------------------------------------------------------------------------
# flag and bot wiring
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("flag", "directory", "expected"), [
    (None, "/abs/outbox", "/abs/outbox"),
    ("1", "/abs/outbox", "/abs/outbox"),
    ("0", "/abs/outbox", None),
    (None, None, None),
    (None, "relative/outbox", None),
])
def test_outbox_dir_from_env(flag, directory, expected):
    env = {}
    if flag is not None:
        env[ob.ASYNC_ENV] = flag
    if directory is not None:
        env[ob.OUTBOX_DIR_ENV] = directory
    assert ob.outbox_dir_from_env(env) == expected


def test_bot_outbox_dir_follows_the_stdio_config(monkeypatch, tmp_path):
    import config

    target = str(tmp_path / "outbox")
    monkeypatch.setattr(config, "MCP_SERVERS_MEMORY", {
        "mem0": {"command": "python", "args": [], "env": {ob.OUTBOX_DIR_ENV: target}},
    })
    assert ob.bot_outbox_dir() == target
    monkeypatch.setattr(config, "MCP_SERVERS_MEMORY", {
        "mem0": {"type": "http", "url": "http://127.0.0.1:1/mcp"},
    })
    assert ob.bot_outbox_dir() is None


def test_bot_config_points_the_stdio_child_at_the_state_dir():
    import config

    env = config.MCP_SERVERS_MEMORY["mem0"]["env"]
    assert env[ob.OUTBOX_DIR_ENV] == os.path.join(config.STATE_DIR, "mem0_add_outbox")


# ---------------------------------------------------------------------------
# server ``add``
# ---------------------------------------------------------------------------


@pytest.fixture
def server(monkeypatch, outbox):
    monkeypatch.setattr(_m, "_ALLOWED_USER_IDS", frozenset({UID}))
    monkeypatch.setattr(_m, "add_memories", AsyncMock(return_value={"results": [{"id": "1"}]}))
    monkeypatch.delenv(ob.ASYNC_ENV, raising=False)
    monkeypatch.delenv(ob.OUTBOX_DIR_ENV, raising=False)
    return outbox


async def _add(**kwargs) -> str:
    return await _m.add(user_message="u", assistant_message="a", user_id=UID, **kwargs)


@pytest.mark.parametrize(("flag", "with_dir", "queued"), [
    (None, True, True),
    ("1", True, True),
    ("0", True, False),
    (None, False, False),
])
async def test_server_queues_only_when_enabled_and_configured(server, monkeypatch,
                                                              flag, with_dir, queued):
    if flag is not None:
        monkeypatch.setenv(ob.ASYNC_ENV, flag)
    if with_dir:
        monkeypatch.setenv(ob.OUTBOX_DIR_ENV, str(server))

    out = await _add()

    if queued:
        job_id = _pending(server)[0][:-len(".json")]
        assert out == ob.QUEUED_REPLY.format(job_id=job_id)
        _m.add_memories.assert_not_awaited()
    else:
        assert out == f"stored 1 new memories for user={UID}"
        _m.add_memories.assert_awaited_once()
        assert _pending(server) == []


async def test_server_validation_still_rejects_before_queueing(server, monkeypatch):
    monkeypatch.setenv(ob.OUTBOX_DIR_ENV, str(server))
    out = await _m.add(user_message="x" * 128_001, assistant_message="a", user_id=UID)
    assert out.startswith("(rejected:")
    assert not server.exists() or _pending(server) == []


async def test_server_falls_back_to_sync_when_enqueue_fails(server, monkeypatch):
    monkeypatch.setenv(ob.OUTBOX_DIR_ENV, str(server))
    def broken_enqueue(*_args):
        raise OSError("disk full")

    monkeypatch.setattr(_m._add_outbox, "enqueue", broken_enqueue)
    assert await _add() == f"stored 1 new memories for user={UID}"
    _m.add_memories.assert_awaited_once()


async def test_server_falls_back_to_sync_when_the_outbox_is_full(server, monkeypatch):
    monkeypatch.setenv(ob.OUTBOX_DIR_ENV, str(server))
    monkeypatch.setenv(ob.MAX_JOBS_ENV, "1")
    ob.enqueue(str(server), _job("already queued"))
    assert await _add() == f"stored 1 new memories for user={UID}"
    _m.add_memories.assert_awaited_once()
    assert len(_pending(server)) == 1


async def test_queued_job_replays_exactly_the_sync_call(server, monkeypatch):
    provenance = {"context": "earlier turns", "request_id": "evt-9", "source_id": "discord:1",
                  "source_message_ids": ["discord:2"], "source_timestamp": "2026-01-01T00:00:00+09:00",
                  "channel_id": "333333333333333333", "valid_from": 1_700_000_000.5}
    await _add(**provenance)
    sync_call = _m.add_memories.await_args

    monkeypatch.setenv(ob.OUTBOX_DIR_ENV, str(server))
    assert (await _add(**provenance)).startswith("queued for background extraction")
    replay = AsyncMock(return_value=OK_RESULT)
    assert await ob.drain_once(str(server), replay) is True

    assert replay.await_args.args == sync_call.args
    assert replay.await_args.kwargs == sync_call.kwargs
