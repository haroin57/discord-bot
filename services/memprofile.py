"""Opt-in heap growth profiler (issue #145, ADR-0069).

Enabled only when ``KANAE_MEMPROFILE=1``. The caller (``bot.on_ready``) checks
the env var *before* importing this module, so a disabled bot never imports it,
never imports ``tracemalloc`` and never starts a task.

When enabled, one background task:

* every ``KANAE_MEMPROFILE_GAUGE_INTERVAL_S`` (default 300s) logs cheap gauges:
  RSS / anon / swap from ``/proc/self/status``, the unit's cgroup memory / swap
  / pids (main process vs. children), open fds, ``gc.get_count()``, the asyncio
  task count, traced heap size and the sizes of known long-lived registries;
* every ``KANAE_MEMPROFILE_INTERVAL_S`` (default 1800s) takes a tracemalloc
  snapshot (``KANAE_MEMPROFILE_FRAMES`` frames, default 25) and writes the top
  ``KANAE_MEMPROFILE_TOP_N`` (default 25) growth sites by traceback — versus the
  previous snapshot and versus the first one — plus the most common object
  types, to ``BOT_STATE_DIR/memprofile/memprofile-<ts>.json``. Only the newest
  ``KANAE_MEMPROFILE_KEEP`` (default 48) reports are kept. A compact summary is
  logged as ``[MEMPROFILE]`` with the same data in ``extra``.

Any failure in a cycle is logged once and disables the profiler (tracemalloc is
stopped, the task returns). The bot itself is never affected.
"""

from __future__ import annotations

import asyncio
import collections
import gc
import json
import logging
import os
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

ENV_FLAG = "KANAE_MEMPROFILE"
REPORT_PREFIX = "memprofile-"
_BASELINE_NAME = "baseline.snapshot"


def enabled(environ: Mapping[str, str] = os.environ) -> bool:
    """Cheap gate for callers; does not import anything."""
    return environ.get(ENV_FLAG, "").strip() == "1"


@dataclass(frozen=True)
class MemProfileSettings:
    interval_s: float = 1800.0
    gauge_interval_s: float = 300.0
    top_n: int = 25
    frames: int = 25
    keep: int = 48
    type_top_n: int = 30


def _positive(environ: Mapping[str, str], name: str, default: float, cast: type) -> Any:
    raw = environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = cast(raw)
    except ValueError:
        log.warning("%s=%r is not a number; using %s", name, raw, default)
        return default
    if value <= 0:
        log.warning("%s=%r must be > 0; using %s", name, raw, default)
        return default
    return value


def settings_from_env(environ: Mapping[str, str] = os.environ) -> MemProfileSettings:
    return MemProfileSettings(
        interval_s=_positive(environ, "KANAE_MEMPROFILE_INTERVAL_S", 1800.0, float),
        gauge_interval_s=_positive(
            environ, "KANAE_MEMPROFILE_GAUGE_INTERVAL_S", 300.0, float
        ),
        top_n=_positive(environ, "KANAE_MEMPROFILE_TOP_N", 25, int),
        frames=_positive(environ, "KANAE_MEMPROFILE_FRAMES", 25, int),
        keep=_positive(environ, "KANAE_MEMPROFILE_KEEP", 48, int),
    )


# ---------------------------------------------------------------------------
# Gauges
# ---------------------------------------------------------------------------
# (label, module, dotted attribute). Modules are looked up in sys.modules only —
# the profiler never imports a module just to measure it, so a registry whose
# module is not loaded reports nothing instead of changing import order.
REGISTRY_SOURCES: tuple[tuple[str, str, str], ...] = (
    ("session_registry", "services.session", "_sessions_store"),
    ("session_fresh_ts", "services.claude_api.session_store", "_session_timestamps"),
    ("session_sticky", "services.claude_api.session_store", "_session_sticky_model"),
    ("compact_locks", "services.claude_api.compaction", "_compact_locks"),
    ("compact_bg_tasks", "services.claude_api.compaction", "_bg_tasks"),
    ("context_usage_channels", "services.claude_api.loop_observability", "_last_context_tokens"),
    ("retry_budget", "services.claude_api.retry", "_retry_budget"),
    ("microcompact_sticky", "services.claude_api.microcompact", "_sticky"),
    ("user_account_cache", "services.claude_api.client", "_user_account_cache"),
    ("hydrate_locks", "services.guild_context", "_hydrate_locks"),
    ("hydrated", "services.guild_context", "_hydrated"),
    ("top_entities_cache", "services.mem0.graph", "_top_entities_cache"),
    ("priming_keys", "services.mem0.priming", "_buffer"),
    ("codex_sessions", "services.codex_app_server.manager", "_manager._sessions"),
    ("btw_counts", "bot_commands.btw", "_btw_counts"),
    ("last_mem0_record_at", "bot_pipeline.record", "_last_mem0_record_at"),
    ("channel_semas", "bot", "_channel_semas"),
    ("bot_background_tasks", "bot", "_background_tasks"),
    ("turn_outbox", "bot", "_turn_outbox._state.turns"),
)


def _resolve(module_name: str, dotted: str) -> Any:
    obj: Any = sys.modules.get(module_name)
    if obj is None:
        return None
    for part in dotted.split("."):
        if isinstance(obj, Mapping):
            obj = obj.get(part)
        else:
            obj = getattr(obj, part, None)
        if obj is None:
            return None
    return obj


def registry_sizes(
    sources: tuple[tuple[str, str, str], ...] = REGISTRY_SOURCES,
) -> dict[str, int]:
    sizes: dict[str, int] = {}
    for label, module_name, dotted in sources:
        try:
            obj = _resolve(module_name, dotted)
            if obj is not None:
                sizes[label] = len(obj)
        except Exception:  # noqa: BLE001 - one bad gauge must not stop the rest
            continue
    return sizes


def _proc_status() -> dict[str, int]:
    """VmRSS / RssAnon / VmSwap in KiB from /proc/self/status (Linux only)."""
    wanted = {"VmRSS": "rss_kb", "RssAnon": "anon_kb", "VmSwap": "swap_kb"}
    out: dict[str, int] = {}
    try:
        with open("/proc/self/status", encoding="ascii") as fh:
            for line in fh:
                key, _, rest = line.partition(":")
                if key in wanted:
                    out[wanted[key]] = int(rest.split()[0])
    except (OSError, ValueError, IndexError):
        pass
    return out


def _cgroup_stats() -> dict[str, int]:
    """Whole-unit numbers (cgroup v2), to tell main-process growth apart from
    short-lived children (Bash tool commands, per-request MCP stdio servers)
    that share the systemd unit's cgroup."""
    out: dict[str, int] = {}
    try:
        with open("/proc/self/cgroup", encoding="ascii") as fh:
            rel = next(
                (line.split(":", 2)[2].strip() for line in fh if line.startswith("0::")),
                None,
            )
        if not rel:
            return out
        base = Path("/sys/fs/cgroup") / rel.lstrip("/")
        for name, key in (
            ("memory.current", "cgroup_mem_kb"),
            ("memory.swap.current", "cgroup_swap_kb"),
        ):
            try:
                out[key] = int((base / name).read_text().strip()) // 1024
            except (OSError, ValueError):
                pass
        try:
            out["cgroup_pids"] = int((base / "pids.current").read_text().strip())
        except (OSError, ValueError):
            pass
    except (OSError, IndexError):
        pass
    return out


def _open_fds() -> int | None:
    try:
        return len(os.listdir("/proc/self/fd"))
    except OSError:
        return None


def collect_gauges(tracemalloc_mod: Any | None = None) -> dict[str, Any]:
    gauges: dict[str, Any] = dict(_proc_status())
    gauges.update(_cgroup_stats())
    gauges["open_fds"] = _open_fds()
    gauges["gc_count"] = list(gc.get_count())
    try:
        gauges["asyncio_tasks"] = len(asyncio.all_tasks())
    except RuntimeError:
        pass
    if tracemalloc_mod is not None and tracemalloc_mod.is_tracing():
        current, peak = tracemalloc_mod.get_traced_memory()
        gauges["traced_kb"] = current // 1024
        gauges["traced_peak_kb"] = peak // 1024
        gauges["tracemalloc_overhead_kb"] = tracemalloc_mod.get_tracemalloc_memory() // 1024
    gauges["registries"] = registry_sizes()
    return gauges


def top_object_types(limit: int) -> list[list[Any]]:
    counts: collections.Counter[str] = collections.Counter(
        type(obj).__qualname__ for obj in gc.get_objects()
    )
    return [[name, n] for name, n in counts.most_common(limit)]


# ---------------------------------------------------------------------------
# Snapshot diff
# ---------------------------------------------------------------------------
def _filtered(tracemalloc_mod: Any, snapshot: Any) -> Any:
    return snapshot.filter_traces(
        (
            tracemalloc_mod.Filter(False, tracemalloc_mod.__file__),
            tracemalloc_mod.Filter(False, "<frozen importlib._bootstrap>"),
            tracemalloc_mod.Filter(False, "<frozen importlib._bootstrap_external>"),
            tracemalloc_mod.Filter(False, "<unknown>"),
        )
    )


def diff_top(current: Any, previous: Any, top_n: int) -> list[dict[str, Any]]:
    """Top growth sites (by size_diff, growth only) grouped by traceback."""
    stats = current.compare_to(previous, "traceback")
    growth = [s for s in stats if s.size_diff > 0]
    growth.sort(key=lambda s: s.size_diff, reverse=True)
    rows: list[dict[str, Any]] = []
    for stat in growth[:top_n]:
        frames = [f"{frame.filename}:{frame.lineno}" for frame in stat.traceback]
        rows.append(
            {
                "size_diff_kb": round(stat.size_diff / 1024, 1),
                "size_kb": round(stat.size / 1024, 1),
                "count_diff": stat.count_diff,
                "count": stat.count,
                # innermost frame first: that's the allocation site
                "site": frames[-1] if frames else "?",
                "traceback": frames[::-1],
            }
        )
    return rows


def prune_reports(out_dir: Path, keep: int) -> None:
    reports = sorted(out_dir.glob(f"{REPORT_PREFIX}*.json"))
    for stale in reports[: max(0, len(reports) - keep)]:
        try:
            stale.unlink()
        except OSError:
            pass


class MemProfiler:
    """Owns tracemalloc state for one process lifetime."""

    def __init__(
        self,
        settings: MemProfileSettings,
        out_dir: Path,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.settings = settings
        self.out_dir = out_dir
        self._clock = clock
        self._tm: Any = None
        self._previous: Any = None
        self._baseline_path = out_dir / _BASELINE_NAME
        self.disabled = False
        self._seq = 0
        self._owns_tracing = False

    def start(self) -> None:
        import tracemalloc

        from services.runtime_bootstrap import ensure_private_directory

        ensure_private_directory(str(self.out_dir))
        self._tm = tracemalloc
        if not tracemalloc.is_tracing():
            tracemalloc.start(self.settings.frames)
            self._owns_tracing = True
        baseline = _filtered(tracemalloc, tracemalloc.take_snapshot())
        # The baseline lives on disk so only one snapshot (the previous one) is
        # resident at a time.
        baseline.dump(str(self._baseline_path))
        self._previous = baseline

    def stop(self) -> None:
        self.disabled = True
        self._previous = None
        if self._owns_tracing and self._tm.is_tracing():
            self._tm.stop()
        self._owns_tracing = False

    def gauges(self) -> dict[str, Any]:
        return collect_gauges(self._tm)

    def snapshot_cycle(self, gauges: dict[str, Any]) -> dict[str, Any]:
        """Take a snapshot, diff it, write a report. Blocking; run in a thread.

        ``gauges`` is collected by the caller on the event loop thread (the
        asyncio task count is only visible there)."""
        tm = self._tm
        current = _filtered(tm, tm.take_snapshot())
        since_previous = diff_top(current, self._previous, self.settings.top_n)
        baseline = tm.Snapshot.load(str(self._baseline_path))
        since_start = diff_top(current, baseline, self.settings.top_n)
        del baseline
        self._previous = current
        now = self._clock()
        report = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now)),
            "pid": os.getpid(),
            "gauges": gauges,
            "top_types": top_object_types(self.settings.type_top_n),
            "since_previous": since_previous,
            "since_start": since_start,
        }
        stamp = time.strftime("%Y%m%dT%H%M%S", time.localtime(now))
        self._seq += 1
        path = self.out_dir / f"{REPORT_PREFIX}{stamp}-{self._seq:05d}.json"
        from utils.atomic_write import atomic_write_text

        atomic_write_text(path, json.dumps(report, ensure_ascii=False, indent=1))
        prune_reports(self.out_dir, self.settings.keep)
        report["path"] = str(path)
        return report


def _summary(rows: list[dict[str, Any]], limit: int = 5) -> list[str]:
    return [f"+{row['size_diff_kb']}KiB {row['site']}" for row in rows[:limit]]


async def run(
    out_dir: Path | None = None,
    settings: MemProfileSettings | None = None,
    *,
    sleep: Callable[[float], Any] = asyncio.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    max_cycles: int | None = None,
) -> None:
    """Background loop. Never raises (except cancellation)."""
    settings = settings or settings_from_env()
    if out_dir is None:
        from config import paths

        out_dir = Path(paths.STATE_DIR) / "memprofile"
    profiler = MemProfiler(settings, out_dir)
    try:
        await asyncio.to_thread(profiler.start)
    except Exception:
        log.exception("[MEMPROFILE] start failed; profiler disabled")
        profiler.stop()
        return
    log.warning(
        "[MEMPROFILE] enabled: tracemalloc frames=%d interval=%.0fs gauges=%.0fs "
        "top_n=%d keep=%d dir=%s (expect extra CPU and memory while on)",
        settings.frames,
        settings.interval_s,
        settings.gauge_interval_s,
        settings.top_n,
        settings.keep,
        out_dir,
    )
    tick = min(settings.gauge_interval_s, settings.interval_s)
    next_snapshot = monotonic() + settings.interval_s
    cycles = 0
    try:
        while max_cycles is None or cycles < max_cycles:
            await sleep(tick)
            cycles += 1
            try:
                gauges = profiler.gauges()
                if monotonic() >= next_snapshot:
                    next_snapshot = monotonic() + settings.interval_s
                    report = await asyncio.to_thread(profiler.snapshot_cycle, gauges)
                    log.info(
                        "[MEMPROFILE] snapshot rss_kb=%s swap_kb=%s traced_kb=%s "
                        "top_since_previous=%s top_since_start=%s report=%s",
                        report["gauges"].get("rss_kb"),
                        report["gauges"].get("swap_kb"),
                        report["gauges"].get("traced_kb"),
                        _summary(report["since_previous"]),
                        _summary(report["since_start"]),
                        report["path"],
                        extra={
                            "memprofile": {
                                "gauges": report["gauges"],
                                "since_previous": report["since_previous"][:10],
                                "since_start": report["since_start"][:10],
                            }
                        },
                    )
                else:
                    log.info(
                        "[MEMPROFILE] gauges rss_kb=%s anon_kb=%s swap_kb=%s "
                        "cgroup_mem_kb=%s cgroup_swap_kb=%s cgroup_pids=%s fds=%s "
                        "tasks=%s registries=%s",
                        gauges.get("rss_kb"),
                        gauges.get("anon_kb"),
                        gauges.get("swap_kb"),
                        gauges.get("cgroup_mem_kb"),
                        gauges.get("cgroup_swap_kb"),
                        gauges.get("cgroup_pids"),
                        gauges.get("open_fds"),
                        gauges.get("asyncio_tasks"),
                        gauges.get("registries"),
                        extra={"memprofile": {"gauges": gauges}},
                    )
            except Exception:
                log.exception("[MEMPROFILE] cycle failed; profiler disabled")
                return
    finally:
        profiler.stop()
