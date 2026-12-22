"""Durable outbox for the mem0 MCP ``add`` tool (issue #151 A1, ADR-0074).

On the bot's Claude route the mem0 MCP server is a per-turn stdio child that
is killed about 2 s after the turn ends, so a queue inside the child would be
lost. The child therefore writes one JSON file per ``add`` call into a private
directory and returns at once (:func:`enqueue`); the long-lived bot process
drains that directory with a single worker that performs the real
``add_memories`` call (:func:`drain_worker`).

Delivery is at-least-once. A job's attempt counter is written before the
``add_memories`` call, so a job that was running when the bot died is retried
on restart and may be extracted twice; Mem0's own duplicate handling
(near-duplicate check, and the request_id journal on the alpha path) absorbs
most of that. A job that keeps failing is moved to ``dead/`` after
``MEM0_ADD_OUTBOX_MAX_ATTEMPTS`` attempts, or at once when the provider reports
a failure that repeats for the same input.

Logs carry the job id (a hash), attempt, elapsed time and outcome only — never
the memory text or user ids.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import stat
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from utils.atomic_write import atomic_write_json

log = logging.getLogger(__name__)

OUTBOX_DIR_ENV = "MEM0_ADD_OUTBOX_DIR"
ASYNC_ENV = "MEM0_MCP_ADD_ASYNC"
MAX_JOBS_ENV = "MEM0_ADD_OUTBOX_MAX_JOBS"
MAX_ATTEMPTS_ENV = "MEM0_ADD_OUTBOX_MAX_ATTEMPTS"
DEFAULT_MAX_JOBS = 500
DEFAULT_MAX_ATTEMPTS = 5
RETRY_BASE_S = 60.0
RETRY_MAX_S = 1800.0
DEAD_DIR = "dead"

QUEUED_REPLY = (
    "queued for background extraction (job={job_id}); it becomes searchable "
    "in about 30 s; do not call add again for this content"
)

_SUFFIX = ".json"
_JOB_VERSION = 1
_JOB_ID_RE = re.compile(r"[0-9a-f]{32}")
_USER_ID_RE = re.compile(r"[0-9]{15,22}")
_ROLES = frozenset({"system", "user", "assistant"})
# Three 128k-character fields of UTF-8 plus provenance stay far below this.
_MAX_JOB_BYTES = 4 * 1024 * 1024


class OutboxFull(RuntimeError):
    """The outbox already holds ``MEM0_ADD_OUTBOX_MAX_JOBS`` pending jobs."""


class InvalidJob(ValueError):
    """A job file that can never be run; its message names the field, not its value."""


def outbox_dir_from_env(environ: Mapping[str, str] | None = None) -> str | None:
    """Outbox the ``add`` tool should queue into, or None for the synchronous add."""
    env = os.environ if environ is None else environ
    # MEM0_MCP_ADD_ASYNC: "1" (default) queues ``add`` for the bot's worker and
    # returns at once; "0" restores the synchronous add that awaits extraction.
    if env.get(ASYNC_ENV, "1") == "0":
        return None
    # Set only on the bot-owned stdio child (config.MCP_SERVERS_MEMORY), never
    # on the shared HTTP daemon, which therefore keeps the synchronous add.
    value = env.get(OUTBOX_DIR_ENV, "")
    return value if value and os.path.isabs(value) else None


def bot_outbox_dir() -> str | None:
    """Outbox the bot's own stdio mem0 child writes to, or None when it has none.

    None when the mem0 server is not a bot-spawned stdio child (e.g. replaced
    by a remote endpoint): nothing can then enqueue, so no worker is needed.
    """
    from config import MCP_SERVERS_MEMORY

    cfg = MCP_SERVERS_MEMORY.get("mem0")
    if not isinstance(cfg, dict) or "command" not in cfg:
        return None
    env = cfg.get("env")
    if not isinstance(env, dict):
        return None
    value = env.get(OUTBOX_DIR_ENV)
    return value if isinstance(value, str) and os.path.isabs(value) else None


def _env_int(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError:
        return default
    return value if value > 0 else default


def max_jobs() -> int:
    return _env_int(MAX_JOBS_ENV, DEFAULT_MAX_JOBS)


def max_attempts() -> int:
    return _env_int(MAX_ATTEMPTS_ENV, DEFAULT_MAX_ATTEMPTS)


def _private_dir(path: str) -> None:
    """Create ``path`` as a 0700 directory; refuse a symlink or a non-directory."""
    os.makedirs(path, mode=0o700, exist_ok=True)
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode):
        raise NotADirectoryError("mem0 add outbox path is not a directory")
    if stat.S_IMODE(info.st_mode) != 0o700:
        os.chmod(path, 0o700)


def job_id_for(job: Mapping[str, Any]) -> str:
    """Stable id: per (user, request_id) when given, else per exact content."""
    request_id = job.get("request_id")
    if request_id:
        material: list[Any] = ["request", job["user_id"], request_id]
    else:
        material = ["content", job["user_id"], job["messages"], job.get("metadata") or {}]
    encoded = json.dumps(material, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:32]


def _check_job(job: Any) -> None:
    """Raise InvalidJob unless ``job`` has the shape ``add`` would have passed on."""
    if not isinstance(job, dict) or job.get("version") != _JOB_VERSION:
        raise InvalidJob("unknown job version")
    if not isinstance(job.get("job_id"), str) or not _JOB_ID_RE.fullmatch(job["job_id"]):
        raise InvalidJob("invalid job id")
    if not isinstance(job.get("user_id"), str) or not _USER_ID_RE.fullmatch(job["user_id"]):
        raise InvalidJob("invalid user id")
    messages = job.get("messages")
    if not isinstance(messages, list) or not messages or not all(
        isinstance(m, dict) and m.get("role") in _ROLES and isinstance(m.get("content"), str)
        for m in messages
    ):
        raise InvalidJob("invalid messages")
    if job.get("metadata") is not None and not isinstance(job["metadata"], dict):
        raise InvalidJob("invalid metadata")
    for key in ("enqueued_at", "next_attempt_at"):
        if isinstance(job.get(key), bool) or not isinstance(job.get(key), (int, float)):
            raise InvalidJob(f"invalid {key}")
    if isinstance(job.get("attempts"), bool) or not isinstance(job.get("attempts"), int):
        raise InvalidJob("invalid attempts")


def _pending_names(outbox_dir: str) -> list[str]:
    try:
        entries = list(os.scandir(outbox_dir))
    except FileNotFoundError:
        return []
    return [e.name for e in entries
            if e.name.endswith(_SUFFIX) and e.is_file(follow_symlinks=False)]


def pending_count(outbox_dir: str) -> int:
    return len(_pending_names(outbox_dir))


def enqueue(outbox_dir: str, job: Mapping[str, Any]) -> str:
    """Write ``job`` durably and return its id; a repeat of a queued job is a no-op.

    ``job`` carries ``user_id``, ``messages``, ``metadata`` (or None) and
    ``request_id`` (or None) exactly as the synchronous ``add`` computes them.
    Raises :class:`OutboxFull` when the queue is at its bound.
    """
    job_id = job_id_for(job)
    record = {
        "version": _JOB_VERSION,
        "job_id": job_id,
        "user_id": job["user_id"],
        "messages": job["messages"],
        "metadata": job.get("metadata") or None,
        "request_id": job.get("request_id") or None,
        "enqueued_at": time.time(),
        "attempts": 0,
        "next_attempt_at": 0.0,
    }
    _check_job(record)
    _private_dir(outbox_dir)
    path = os.path.join(outbox_dir, job_id + _SUFFIX)
    if os.path.lexists(path):
        return job_id
    if pending_count(outbox_dir) >= max_jobs():
        raise OutboxFull("mem0 add outbox is full")
    atomic_write_json(path, record, mode=0o600, indent=None)
    return job_id


def _read_job(path: str) -> dict:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as handle:
        raw = handle.read(_MAX_JOB_BYTES + 1)
    if len(raw) > _MAX_JOB_BYTES:
        raise InvalidJob("job file too large")
    try:
        job = json.loads(raw)
    except ValueError as exc:  # JSONDecodeError / UnicodeDecodeError
        raise InvalidJob("not a JSON job") from exc
    _check_job(job)
    if os.path.basename(path) != job["job_id"] + _SUFFIX:
        raise InvalidJob("file name does not match the job id")
    return job


def _move_to_dead(outbox_dir: str, name: str) -> None:
    dead = os.path.join(outbox_dir, DEAD_DIR)
    _private_dir(dead)
    with contextlib.suppress(FileNotFoundError):
        os.replace(os.path.join(outbox_dir, name), os.path.join(dead, name))


def _claim_next(outbox_dir: str, now: float) -> tuple[str, dict] | None:
    """Pick the oldest due job and count the attempt before it runs."""
    due: list[tuple[str, dict]] = []
    for name in _pending_names(outbox_dir):
        path = os.path.join(outbox_dir, name)
        try:
            job = _read_job(path)
        except FileNotFoundError:
            continue
        except InvalidJob as exc:
            log.warning("Mem0 add outbox: job=%s invalid (%s); moved to %s/",
                        name[: -len(_SUFFIX)][:32], exc, DEAD_DIR)
            _move_to_dead(outbox_dir, name)
            continue
        except OSError as exc:
            log.warning("Mem0 add outbox: job=%s not readable now: %s",
                        name[: -len(_SUFFIX)][:32], type(exc).__name__)
            continue
        if job["next_attempt_at"] <= now:
            due.append((path, job))
    if not due:
        return None
    path, job = min(due, key=lambda item: (item[1]["enqueued_at"], item[1]["job_id"]))
    job["attempts"] += 1
    job["last_attempt_at"] = now
    atomic_write_json(path, job, mode=0o600, indent=None)
    return path, job


def _failure_kind(result: Any) -> tuple[str, float]:
    """(``deterministic`` | ``transient``, retry-after floor) for a non-ok result.

    Reuses the batch recorder's classification (issues #103 / #115) so both
    ingest paths agree on which provider errors are worth retrying.
    """
    from bot_record import _classify_provider_failure, _retry_after_floor

    return _classify_provider_failure(result), _retry_after_floor(result)


def _settle(outbox_dir: str, path: str, job: dict, result: Any,
            error: str | None, elapsed: float) -> None:
    job_id, attempt = job["job_id"], job["attempts"]
    if error is None:
        from services.mem0.api_contracts import contracts

        outcome = contracts.classify_add_outcome(result)
        if outcome.status == "ok":
            with contextlib.suppress(FileNotFoundError):
                os.unlink(path)
            log.info("Mem0 add outbox: job=%s attempt=%d elapsed=%.1fs outcome=stored(%d)",
                     job_id, attempt, elapsed, outcome.stored)
            return
        kind, floor = _failure_kind(result)
        reason = f"{outcome.status} ({kind})"
    else:
        kind, floor, reason = "transient", 0.0, f"exception {error}"
    job["last_error"] = reason
    if kind == "deterministic" or attempt >= max_attempts():
        atomic_write_json(path, job, mode=0o600, indent=None)
        _move_to_dead(outbox_dir, os.path.basename(path))
        log.warning("Mem0 add outbox: job=%s attempt=%d elapsed=%.1fs outcome=dead %s",
                    job_id, attempt, elapsed, reason)
        return
    delay = max(min(RETRY_BASE_S * 2 ** (attempt - 1), RETRY_MAX_S), floor)
    job["next_attempt_at"] = time.time() + delay
    atomic_write_json(path, job, mode=0o600, indent=None)
    log.warning("Mem0 add outbox: job=%s attempt=%d elapsed=%.1fs outcome=retry in %.0fs %s",
                job_id, attempt, elapsed, delay, reason)


async def drain_once(
    outbox_dir: str,
    add_fn: Callable[..., Awaitable[Any]],
    *,
    now: float | None = None,
) -> bool:
    """Run the oldest due job through ``add_fn``; False when none is due."""
    claimed = await asyncio.to_thread(
        _claim_next, outbox_dir, time.time() if now is None else now,
    )
    if claimed is None:
        return False
    path, job = claimed
    metadata = job.get("metadata")
    started = time.monotonic()
    result: Any = None
    error: str | None = None
    try:
        # Same call the synchronous ``add`` tool makes.
        result = await add_fn(job["messages"], user_id=job["user_id"],
                              **({"metadata": metadata} if metadata else {}))
    except Exception as exc:  # noqa: BLE001 - every failure is retried or dead-lettered
        error = type(exc).__name__
    await asyncio.to_thread(
        _settle, outbox_dir, path, job, result, error, time.monotonic() - started,
    )
    return True


async def drain_worker(
    outbox_dir: str,
    add_fn: Callable[..., Awaitable[Any]],
    *,
    poll_s: float = 2.0,
    stop_event: asyncio.Event | None = None,
) -> None:
    """Drain ``outbox_dir`` one job at a time, oldest first, until cancelled or stopped."""
    log.info("Mem0 add outbox worker started (pending=%d)",
             await asyncio.to_thread(pending_count, outbox_dir))
    while stop_event is None or not stop_event.is_set():
        try:
            worked = await drain_once(outbox_dir, add_fn)
        except Exception as exc:  # noqa: BLE001 - keep the worker alive
            log.warning("Mem0 add outbox tick failed: %s", type(exc).__name__)
            worked = False
        if worked:
            continue
        if stop_event is None:
            await asyncio.sleep(poll_s)
        else:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=poll_s)


__all__ = [
    "ASYNC_ENV", "DEAD_DIR", "MAX_ATTEMPTS_ENV", "MAX_JOBS_ENV", "OUTBOX_DIR_ENV",
    "InvalidJob", "OutboxFull", "QUEUED_REPLY", "bot_outbox_dir", "drain_once", "drain_worker",
    "enqueue", "job_id_for", "max_attempts", "max_jobs", "outbox_dir_from_env",
    "pending_count",
]
