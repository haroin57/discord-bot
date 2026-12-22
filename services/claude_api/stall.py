"""Stream stall watchdog for the direct-API path.

Polls a heartbeat every 10 s. After ``stall_threshold_s`` without a heartbeat
it fires ``status_callback`` once ("⏳ delayed"); after ``idle_timeout_s``
it cancels the parent task ("stream idle").

Differs from services/claude_sdk.py:547-566 in three ways:

1. **Async context manager** rather than an inline coroutine — keeps the
   lifecycle inside ``async with`` for guaranteed cleanup.
2. **Calls ``status_callback`` on stall.** The SDK-era watchdog only logged.
3. **Accepts ``cancel_event: asyncio.Event``** as a placeholder for the
   manual-cancel feature planned in keen-strolling-thunder.md. Currently
   never set; auto-cancel at ``idle_timeout_s`` is preserved.
"""

import asyncio
import logging
import time

from config import (
    STREAM_IDLE_TIMEOUT_S,
    STREAM_STALL_STATUS_ENABLED,
    STREAM_STALL_THRESHOLD_S,
)

from services.claude_api.status import _safe_status

log = logging.getLogger(__name__)


class StallWatchdog:
    def __init__(
        self,
        channel_id: int,
        status_callback=None,
        *,
        stall_threshold_s: float = STREAM_STALL_THRESHOLD_S,
        idle_timeout_s: float = STREAM_IDLE_TIMEOUT_S,
        cancel_event: asyncio.Event | None = None,
        poll_interval_s: float = 10.0,
    ):
        self.channel_id = channel_id
        self.status_callback = status_callback
        self.stall_threshold_s = stall_threshold_s
        self.idle_timeout_s = idle_timeout_s
        self.cancel_event = cancel_event
        self.poll_interval_s = poll_interval_s
        self._last = time.monotonic()
        self._warned = False
        self._task: asyncio.Task | None = None
        self._parent: asyncio.Task | None = None
        self._stream_idle = False
        self._inflight = 0

    def heartbeat(self) -> None:
        self._last = time.monotonic()
        self._warned = False

    def tool_begin(self) -> None:
        """Mark a tool-execution phase as in flight (CLI parity, ADR-0045).

        The CLI's async-agent stall watchdog (H$$, 2.1.170) defers firing
        while tool_use ids await their tool_result — a long-running tool is
        progress, not a stall. Tools have their own deadline
        (TOOL_CALL_TIMEOUT_S), so deferral cannot hide a genuinely hung tool.
        Counter-based so concurrent phases compose."""
        self._inflight += 1

    def tool_end(self) -> None:
        self._inflight = max(0, self._inflight - 1)
        self.heartbeat()

    @property
    def stream_idle(self) -> bool:
        return self._stream_idle

    async def __aenter__(self) -> "StallWatchdog":
        self._parent = asyncio.current_task()
        self._task = asyncio.create_task(self._run())
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        return False

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self.poll_interval_s)
            idle = time.monotonic() - self._last

            # Manual-cancel (currently a no-op since cancel_event is never set
            # in this PR; wired for keen-strolling-thunder.md).
            if self.cancel_event is not None and self.cancel_event.is_set():
                log.info("[ch=%d] cancel_event set, cancelling", self.channel_id)
                self._stream_idle = True
                if self._parent is not None:
                    self._parent.cancel("user cancel")
                return

            if idle > self.idle_timeout_s:
                if self._inflight > 0:
                    # CLI parity (2.1.170 H$$): "stall watchdog deferred —
                    # N tool(s) in flight". Re-arm with a full budget; the
                    # tool leg owns its own deadline (TOOL_CALL_TIMEOUT_S)
                    # and tool_end() heartbeats on completion.
                    log.info(
                        "[ch=%d] stall watchdog deferred — %d tool phase(s) "
                        "in flight",
                        self.channel_id, self._inflight,
                    )
                    self._last = time.monotonic()
                    continue
                log.warning(
                    "[ch=%d] stream idle for %.0fs, cancelling",
                    self.channel_id, idle,
                )
                await _safe_status(
                    self.status_callback,
                    f"⏰ ストリームが {int(idle)} 秒応答なし、中断します",
                )
                self._stream_idle = True
                if self._parent is not None:
                    self._parent.cancel("stream idle")
                return

            if idle > self.stall_threshold_s and not self._warned:
                if self._inflight > 0:
                    # A running tool is progress, not a stalled stream (same
                    # reasoning as the deferral above): no warning and no
                    # "waiting on API" status. Once per idle period; tool_end()
                    # heartbeats and clears _warned, so a genuine stall after
                    # the tool phase still warns.
                    log.info(
                        "[ch=%d] tool phase in flight: inflight=%d idle_s=%.0f",
                        self.channel_id, self._inflight, idle,
                    )
                    self._warned = True
                    continue
                log.warning(
                    "[ch=%d] stream stall: no message for %.0fs "
                    "phase=stream inflight=%d idle_s=%.0f threshold_s=%.0f",
                    self.channel_id, idle, self._inflight, idle,
                    self.stall_threshold_s,
                )
                # Surface a user-facing "waiting on API" status so a genuine
                # no-event stall reads differently from "💭 thinking". Safe:
                # the watchdog heartbeats on every stream event (thinking_delta
                # included), so legitimate extended thinking never reaches here.
                # _warned gates it to once per idle period (reset on heartbeat).
                if STREAM_STALL_STATUS_ENABLED:
                    await _safe_status(
                        self.status_callback,
                        f"⏳ 応答待ち（API応答なし {int(idle)}秒）",
                    )
                self._warned = True
