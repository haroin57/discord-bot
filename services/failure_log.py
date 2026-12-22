"""Diagnosable, rate-limited logging for repeated background failures (issue #121).

Logging only ``type(exc).__name__`` hid a vendored-package signature mismatch
for 15 hours (821 identical ``TypeError`` lines, no message). These helpers
keep the exception message (secret-redacted, bounded) and the traceback, while
a failure that repeats every tick logs its traceback once and then a count.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable

from services.structured_log import _redact_text

_MAX_DETAIL = 300


def describe_exc(exc: BaseException) -> str:
    """``Type: message`` on one line, secret-redacted, at most 300 chars.

    Safe for log arguments and for persisted state (batch ``last_error``,
    dead-letter records), which the JSON log formatter never redacts.
    """
    message = " ".join(str(exc).split())
    text = f"{type(exc).__name__}: {message}" if message else type(exc).__name__
    return _redact_text(text)[:_MAX_DETAIL]


class RepeatedFailureLog:
    """Log the first failure of a kind with traceback, then counts.

    A "kind" is :func:`describe_exc` of the exception, so a different message
    is a new kind and gets its own traceback. Repeats of the current kind are
    counted and summarized at most once per ``summary_interval_s``;
    :meth:`success` closes the streak and reports how many were suppressed.
    """

    def __init__(self, logger: logging.Logger, what: str, *, level: int = logging.WARNING,
                 summary_interval_s: float = 300.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._log = logger
        self._what = what
        self._level = level
        self._interval = summary_interval_s
        self._clock = clock
        self._lock = threading.Lock()
        self._kind: str | None = None
        self._repeats = 0  # failures of the current kind not yet logged
        self._total = 0
        self._last_emit = 0.0

    def failure(self, exc: BaseException, context: str = "") -> None:
        detail = describe_exc(exc)
        suffix = f" ({context})" if context else ""
        with self._lock:
            now = self._clock()
            self._total += 1
            if detail != self._kind:
                # Unsummarized repeats of the previous kind are reported here.
                dropped = self._repeats
                self._kind, self._repeats, self._last_emit = detail, 0, now
                emit = "first"
            else:
                self._repeats += 1
                emit = "summary" if now - self._last_emit >= self._interval else ""
                if emit:
                    repeats, self._repeats, self._last_emit = self._repeats, 0, now
        if emit == "first":
            if dropped:
                suffix += f" [previous failure repeated {dropped} more time(s)]"
            self._log.log(self._level, "%s failed: %s%s", self._what, detail, suffix,
                          exc_info=(type(exc), exc, exc.__traceback__))
        elif emit == "summary":
            self._log.log(self._level, "%s still failing: %d more time(s) (last: %s)%s",
                          self._what, repeats, detail, suffix)

    def success(self) -> None:
        with self._lock:
            if self._kind is None:
                return
            total, self._kind, self._repeats, self._total = self._total, None, 0, 0
        self._log.info("%s recovered after %d failure(s)", self._what, total)
