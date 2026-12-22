"""Durable outbox for the mem0 MCP ``add`` tool (issue #151 A1, ADR-0074).

On the bot's Claude route the mem0 MCP server is a per-turn stdio child that
is killed about 2 s after the turn ends, so a queue inside the child would be
lost. The child therefore writes one JSON file per ``add`` call into a private
directory and returns at once (:func:`enqueue`); the long-lived bot process
drains that directory with a single worker that performs the real
``add_memories`` call (:func:`drain_worker`).

Delivery is at-least-once. A job's attempt counter and its next retry time
are written before the ``add_memories`` call, so a job that was running when
the bot died is retried after a backoff on restart and may be extracted twice;
Mem0's own duplicate handling (near-duplicate check, and the request_id
journal on the alpha path) absorbs most of that. A job that keeps failing, or
keeps killing the process, is moved to ``dead/`` after
``MEM0_ADD_OUTBOX_MAX_ATTEMPTS`` attempts, or at once when the provider reports
a failure that repeats for the same input. One worker at a time drains a
directory (``fcntl.flock`` on ``.drain.lock``).

Logs carry the job id (a hash), attempt, elapsed time and outcome only — never
the memory text or user ids.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import hashlib
import json
import logging
import math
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
CALL_TIMEOUT_ENV = "MEM0_ADD_OUTBOX_CALL_TIMEOUT_S"
DEFAULT_MAX_JOBS = 500
DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_CALL_TIMEOUT_S = 600.0
RETRY_BASE_S = 60.0
RETRY_MAX_S = 1800.0
STALE_TMP_S = 3600.0
DEAD_DIR = "dead"
LOCK_NAME = ".drain.lock"

QUEUED_REPLY = (
    "queued for background extraction (job={job_id}); it becomes searchable "
    "in about 30 s; do not call add again for this content"
)

_SUFFIX = ".json"
_TMP_SUFFIX = ".tmp"
_JOB_VERSION = 1
_JOB_ID_RE = re.compile(r"[0-9a-f]{32}")
_USER_ID_RE = re.compile(r"[0-9]{15,22}")
_ROLES = frozenset({"system", "user", "assistant"})
# Three 128k-character fields of UTF-8 plus provenance stay far below this.
_MAX_JOB_BYTES = 4 * 1024 * 1024


class SyncRequired(RuntimeError):
    """This ``add`` must run synchronously; the message says why (never the content)."""


class OutboxFull(SyncRequired):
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


def call_timeout_s() -> float:
    """Bound on one ``add_memories`` call; it has no overall timeout of its own."""
    try:
        value = float(os.environ.get(CALL_TIMEOUT_ENV, str(DEFAULT_CALL_TIMEOUT_S)))
    except ValueError:
        return DEFAULT_CALL_TIMEOUT_S
    return value if math.isfinite(value) and value > 0 else DEFAULT_CALL_TIMEOUT_S


def _backoff(attempt: int) -> float:
    return min(RETRY_BASE_S * 2 ** max(0, attempt - 1), RETRY_MAX_S)


def _private_dir(path: str) -> None:
    """Create ``path`` as a 0700 directory; refuse a symlink or a non-directory."""
    os.makedirs(path, mode=0o700, exist_ok=True)
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode):
        raise NotADirectoryError("mem0 add outbox path is not a directory")
    if stat.S_IMODE(info.st_mode) != 0o700:
        os.chmod(path, 0o700)


def _sha256(material: list[Any]) -> str:
    encoded = json.dumps(material, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def content_hash(job: Mapping[str, Any]) -> str:
    """Hash of everything ``add_memories`` receives for this job."""
    return _sha256(["content", job["user_id"], job["messages"], job.get("metadata") or {}])


def job_id_for(job: Mapping[str, Any]) -> str:
    """Stable id: per (user, request_id) when given, else per exact content."""
    request_id = job.get("request_id")
    if request_id:
        return _sha256(["request", job["user_id"], request_id])[:32]
    return content_hash(job)[:32]


def _alpha_rejects_without_request_id(job: Mapping[str, Any]) -> bool:
    """True when the alpha ingest would answer ``request_id_required_for_long_input``.

    The synchronous add returns that error to the model, which can retry with
    a request_id; a queued job could only dead-letter. Same condition as
    ``llm_mem0.ingest._add_via_gate`` (no importable helper exists there).
    """
    if job.get("request_id"):
        return False
    import services.mem0 as mem0_pkg

    if not mem0_pkg._alpha_enabled():
        return False
    from llm_mem0.settings import settings

    if not settings.MEM0_GATE_ENABLED:
        return False
    budget = max(128, int(settings.MEM0_EXTRACT_INPUT_CHARS))
    chunks = max(1, min(64, int(settings.MEM0_EXTRACT_MAX_CHUNKS)))
    capacity = budget + (chunks - 1) * (budget - min(200, budget // 8))
    user_text = "\n\n".join(m["content"] for m in job["messages"] if m.get("role") == "user")
    return len(user_text) > capacity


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
    if not isinstance(job.get("content_sha256"), str):
        raise InvalidJob("invalid content hash")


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
    Raises :class:`SyncRequired` (incl. :class:`OutboxFull`) when this add must
    run synchronously instead.
    """
    job_id = job_id_for(job)
    record = {
        "version": _JOB_VERSION,
        "job_id": job_id,
        "user_id": job["user_id"],
        "messages": job["messages"],
        "metadata": job.get("metadata") or None,
        "request_id": job.get("request_id") or None,
        "content_sha256": content_hash(job),
        "enqueued_at": time.time(),
        "attempts": 0,
        "next_attempt_at": 0.0,
    }
    _check_job(record)
    if _alpha_rejects_without_request_id(record):
        raise SyncRequired("input exceeds the extraction capacity and has no request_id")
    _private_dir(outbox_dir)
    path = os.path.join(outbox_dir, job_id + _SUFFIX)
    if os.path.lexists(path):
        try:
            queued = _read_job(path)
        except FileNotFoundError:
            queued = None  # drained meanwhile: queue it again
        except (InvalidJob, OSError) as exc:
            raise SyncRequired("the queued job with this id is unreadable") from exc
        if queued is not None:
            if queued["content_sha256"] != record["content_sha256"]:
                raise SyncRequired("request_id is already queued with different content")
            return job_id
    if pending_count(outbox_dir) >= max_jobs():
        raise OutboxFull(f"mem0 add outbox is full ({max_jobs()} jobs)")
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


def _label(name: str) -> str:
    return name[: -len(_SUFFIX)][:32] if name.endswith(_SUFFIX) else name[:32]


class JobIndex:
    """Per-file schedule cache so an idle poll does not re-parse every job.

    Keyed by file name and mtime: a file is parsed again only when it changes
    (the drainer's own rewrites) or is new. Files that cannot be read now are
    deferred in memory so they never block the rest of the queue.
    """

    def __init__(self) -> None:
        self._entries: dict[str, tuple[int, float, float]] = {}
        self._deferred: dict[str, float] = {}

    def due(self, outbox_dir: str, now: float) -> list[str]:
        """Names of due jobs, oldest first."""
        try:
            entries = list(os.scandir(outbox_dir))
        except FileNotFoundError:
            self._entries.clear()
            return []
        current: dict[str, tuple[int, float, float]] = {}
        for entry in entries:
            name = entry.name
            if not name.endswith(_SUFFIX) or not entry.is_file(follow_symlinks=False):
                continue
            if self._deferred.get(name, 0.0) > now:
                continue
            try:
                mtime = entry.stat(follow_symlinks=False).st_mtime_ns
            except FileNotFoundError:
                continue
            cached = self._entries.get(name)
            if cached is None or cached[0] != mtime:
                job = self.load(outbox_dir, name, now)
                if job is None:
                    continue
                cached = (mtime, float(job["enqueued_at"]), float(job["next_attempt_at"]))
            current[name] = cached
        self._entries = current
        self._deferred = {n: t for n, t in self._deferred.items() if t > now}
        return [name for _, name in sorted(
            (v[1], n) for n, v in current.items() if v[2] <= now)]

    def load(self, outbox_dir: str, name: str, now: float) -> dict | None:
        """Parse one job; an invalid one goes to dead/, an unreadable one is deferred."""
        try:
            return _read_job(os.path.join(outbox_dir, name))
        except FileNotFoundError:
            return None
        except InvalidJob as exc:
            log.warning("Mem0 add outbox: job=%s invalid (%s); moving to %s/",
                        _label(name), exc, DEAD_DIR)
            self.dead_letter(outbox_dir, name, now)
            return None
        except OSError as exc:
            log.warning("Mem0 add outbox: job=%s not readable now: %s",
                        _label(name), type(exc).__name__)
            self.defer(name, now + RETRY_BASE_S)
            return None

    def dead_letter(self, outbox_dir: str, name: str, now: float) -> None:
        """Move ``name`` to dead/; if that fails, skip it for a while instead."""
        self.forget(name)
        try:
            _move_to_dead(outbox_dir, name)
        except OSError as exc:
            log.warning("Mem0 add outbox: job=%s could not be moved to %s/: %s",
                        _label(name), DEAD_DIR, type(exc).__name__)
            self.defer(name, now + RETRY_BASE_S)

    def defer(self, name: str, until: float) -> None:
        self._entries.pop(name, None)
        self._deferred[name] = until

    def forget(self, name: str) -> None:
        self._entries.pop(name, None)
        self._deferred.pop(name, None)


def _claim_next(outbox_dir: str, now: float,
                index: JobIndex | None = None) -> tuple[str, dict] | None:
    """Pick the oldest due job; record the attempt and its retry time before it runs."""
    if index is None:
        index = JobIndex()
    for name in index.due(outbox_dir, now):
        path = os.path.join(outbox_dir, name)
        job = index.load(outbox_dir, name, now)
        if job is None:
            continue
        if job["next_attempt_at"] > now:
            continue
        if job["attempts"] >= max_attempts():
            # Earlier runs never reached a result (each one killed the process).
            index.dead_letter(outbox_dir, name, now)
            log.warning("Mem0 add outbox: job=%s attempt=%d outcome=dead "
                        "(attempt cap reached without a result)", job["job_id"], job["attempts"])
            continue
        job["attempts"] += 1
        job["last_attempt_at"] = now
        # Written now so a crash during the call does not make a restart retry at once.
        job["next_attempt_at"] = now + _backoff(job["attempts"])
        try:
            atomic_write_json(path, job, mode=0o600, indent=None)
        except OSError as exc:
            log.warning("Mem0 add outbox: job=%s claim write failed: %s",
                        job["job_id"], type(exc).__name__)
            index.defer(name, now + RETRY_BASE_S)
            continue
        index.forget(name)
        return path, job
    return None


def _failure_kind(result: Any) -> tuple[str, float]:
    """(``deterministic`` | ``transient``, retry-after floor) for a non-ok result.

    Reuses the batch recorder's classification (issues #103 / #115) so both
    ingest paths agree on which provider errors are worth retrying.
    """
    from bot_record import _classify_provider_failure, _retry_after_floor

    return _classify_provider_failure(result), _retry_after_floor(result)


def _rewrite_if_present(path: str, job: dict) -> bool:
    """Rewrite ``job`` unless its file is gone (settled by another drainer)."""
    if not os.path.lexists(path):
        log.warning("Mem0 add outbox: job=%s no longer queued; not rewritten", job["job_id"])
        return False
    atomic_write_json(path, job, mode=0o600, indent=None)
    return True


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
        if not _rewrite_if_present(path, job):
            return
        _move_to_dead(outbox_dir, os.path.basename(path))
        log.warning("Mem0 add outbox: job=%s attempt=%d elapsed=%.1fs outcome=dead %s",
                    job_id, attempt, elapsed, reason)
        return
    delay = max(_backoff(attempt), floor)
    job["next_attempt_at"] = time.time() + delay
    if not _rewrite_if_present(path, job):
        return
    log.warning("Mem0 add outbox: job=%s attempt=%d elapsed=%.1fs outcome=retry in %.0fs %s",
                job_id, attempt, elapsed, delay, reason)


async def drain_once(
    outbox_dir: str,
    add_fn: Callable[..., Awaitable[Any]],
    *,
    now: float | None = None,
    index: JobIndex | None = None,
) -> bool:
    """Run the oldest due job through ``add_fn``; False when none is due.

    Callers other than :func:`drain_worker` must make sure no worker drains
    the same directory at the same time.
    """
    claimed = await asyncio.to_thread(
        _claim_next, outbox_dir, time.time() if now is None else now, index,
    )
    if claimed is None:
        return False
    path, job = claimed
    metadata = job.get("metadata")
    started = time.monotonic()
    result: Any = None
    error: str | None = None
    try:
        # Same call the synchronous ``add`` tool makes, bounded so one hung
        # extraction cannot stall the single worker (a timeout is transient).
        result = await asyncio.wait_for(
            add_fn(job["messages"], user_id=job["user_id"],
                   **({"metadata": metadata} if metadata else {})),
            timeout=call_timeout_s(),
        )
    except Exception as exc:  # noqa: BLE001 - every failure is retried or dead-lettered
        error = type(exc).__name__
    await asyncio.to_thread(
        _settle, outbox_dir, path, job, result, error, time.monotonic() - started,
    )
    return True


def _try_lock(outbox_dir: str) -> int | None:
    """Exclusive drainer lock held for the worker's lifetime; None if another holds it."""
    _private_dir(outbox_dir)
    fd = os.open(os.path.join(outbox_dir, LOCK_NAME),
                 os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except BaseException:
        os.close(fd)
        raise
    return fd


def _sweep_stale_tmp(outbox_dir: str, now: float) -> int:
    """Remove temp files a crashed writer left behind (older than STALE_TMP_S)."""
    removed = 0
    try:
        entries = list(os.scandir(outbox_dir))
    except FileNotFoundError:
        return 0
    for entry in entries:
        if not entry.name.endswith(_TMP_SUFFIX) or not entry.is_file(follow_symlinks=False):
            continue
        try:
            if now - entry.stat(follow_symlinks=False).st_mtime > STALE_TMP_S:
                os.unlink(entry.path)
                removed += 1
        except OSError:
            continue  # housekeeping only; never stop the worker over a temp file
    return removed


async def _idle(poll_s: float, stop_event: asyncio.Event | None) -> None:
    if stop_event is None:
        await asyncio.sleep(poll_s)
    else:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop_event.wait(), timeout=poll_s)


async def drain_worker(
    outbox_dir: str,
    add_fn: Callable[..., Awaitable[Any]],
    *,
    poll_s: float = 2.0,
    stop_event: asyncio.Event | None = None,
) -> None:
    """Drain ``outbox_dir`` one job at a time, oldest first, until cancelled or stopped.

    Only the holder of ``<outbox>/.drain.lock`` drains; another worker idles
    and keeps trying to take the lock every ``poll_s``.
    """
    lock_fd: int | None = None
    reported_wait = False
    index = JobIndex()
    try:
        while stop_event is None or not stop_event.is_set():
            if lock_fd is None:
                waiting = f"another drainer holds {LOCK_NAME}"
                try:
                    lock_fd = await asyncio.to_thread(_try_lock, outbox_dir)
                except OSError as exc:
                    waiting = f"lock failed ({type(exc).__name__})"
                if lock_fd is None:
                    if not reported_wait:
                        log.warning("Mem0 add outbox: %s; idling", waiting)
                        reported_wait = True
                    await _idle(poll_s, stop_event)
                    continue
                swept = await asyncio.to_thread(_sweep_stale_tmp, outbox_dir, time.time())
                log.info("Mem0 add outbox worker started (pending=%d, stale_tmp_removed=%d)",
                         await asyncio.to_thread(pending_count, outbox_dir), swept)
            try:
                worked = await drain_once(outbox_dir, add_fn, index=index)
            except Exception as exc:  # noqa: BLE001 - keep the worker alive
                log.warning("Mem0 add outbox tick failed: %s", type(exc).__name__)
                worked = False
            if not worked:
                await _idle(poll_s, stop_event)
    finally:
        if lock_fd is not None:
            os.close(lock_fd)


__all__ = [
    "ASYNC_ENV", "CALL_TIMEOUT_ENV", "DEAD_DIR", "LOCK_NAME", "MAX_ATTEMPTS_ENV",
    "MAX_JOBS_ENV", "OUTBOX_DIR_ENV", "InvalidJob", "JobIndex", "OutboxFull",
    "QUEUED_REPLY", "SyncRequired", "bot_outbox_dir", "call_timeout_s", "content_hash",
    "drain_once", "drain_worker", "enqueue", "job_id_for", "max_attempts", "max_jobs",
    "outbox_dir_from_env", "pending_count",
]
