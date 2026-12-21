"""#145 / ADR-0069: opt-in tracemalloc profiler."""

import ast
import json
import logging
import sys
import tracemalloc
import types
from pathlib import Path

import pytest

from services import memprofile as mp

ROOT = Path(__file__).resolve().parents[2]


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    async def sleep(self, seconds: float) -> None:
        self.now += seconds

    def monotonic(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def no_tracing_leak():
    was_tracing = tracemalloc.is_tracing()
    yield
    if tracemalloc.is_tracing() and not was_tracing:
        tracemalloc.stop()
        pytest.fail("profiler left tracemalloc running")


def test_disabled_by_default():
    assert not mp.enabled({})
    assert not mp.enabled({"KANAE_MEMPROFILE": "0"})
    assert mp.enabled({"KANAE_MEMPROFILE": "1"})


def test_module_has_no_import_time_side_effects():
    tree = ast.parse((ROOT / "services" / "memprofile.py").read_text())
    top_level_imports = {
        alias.name
        for node in tree.body
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in node.names
    }
    assert "tracemalloc" not in top_level_imports
    assert not any(
        isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
        for node in tree.body
    )


def test_bot_imports_profiler_only_behind_env_gate():
    tree = ast.parse((ROOT / "bot.py").read_text())
    top_level = {
        alias.name
        for node in tree.body
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in node.names
    }
    assert "memprofile" not in top_level
    assert "services.memprofile" not in top_level
    gated = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.If) and "KANAE_MEMPROFILE" in ast.unparse(node.test)
    ]
    assert gated, "on_ready must gate the profiler on KANAE_MEMPROFILE"
    assert any("memprofile" in ast.unparse(node) for node in gated)


def test_settings_from_env_and_fallbacks(caplog):
    s = mp.settings_from_env(
        {
            "KANAE_MEMPROFILE_INTERVAL_S": "600",
            "KANAE_MEMPROFILE_TOP_N": "5",
            "KANAE_MEMPROFILE_KEEP": "abc",
            "KANAE_MEMPROFILE_FRAMES": "-3",
        }
    )
    assert s.interval_s == 600.0
    assert s.top_n == 5
    assert s.keep == mp.MemProfileSettings().keep
    assert s.frames == mp.MemProfileSettings().frames


def test_registry_sizes_never_import(monkeypatch):
    fake = types.ModuleType("fake_registry_mod")
    fake.things = {1: 1, 2: 2}
    fake.holder = types.SimpleNamespace(state={"turns": {"a": 1}})
    monkeypatch.setitem(sys.modules, "fake_registry_mod", fake)
    sizes = mp.registry_sizes(
        (
            ("things", "fake_registry_mod", "things"),
            ("nested", "fake_registry_mod", "holder.state.turns"),
            ("absent", "module_that_is_not_loaded_xyz", "x"),
        )
    )
    assert sizes == {"things": 2, "nested": 1}
    assert "module_that_is_not_loaded_xyz" not in sys.modules


async def test_run_writes_bounded_reports_and_stops_tracing(tmp_path, caplog):
    clock = FakeClock()
    retained: list[bytearray] = []
    settings = mp.MemProfileSettings(
        interval_s=60, gauge_interval_s=30, top_n=5, frames=5, keep=2
    )

    async def sleep(seconds: float) -> None:
        retained.append(bytearray(256 * 1024))  # a "leak" between snapshots
        await clock.sleep(seconds)

    caplog.set_level(logging.INFO, logger="services.memprofile")
    await mp.run(
        tmp_path, settings, sleep=sleep, monotonic=clock.monotonic, max_cycles=8
    )

    assert not tracemalloc.is_tracing()
    reports = sorted(tmp_path.glob("memprofile-*.json"))
    assert len(reports) == 2  # 4 snapshots taken, only `keep` retained
    report = json.loads(reports[-1].read_text())
    assert report["since_start"][0]["size_diff_kb"] >= 1024
    assert report["since_start"][0]["site"].endswith(
        f"test_memprofile.py:{sleep.__code__.co_firstlineno + 1}"
    )
    assert "rss_kb" in report["gauges"]
    assert report["top_types"]
    messages = [r.getMessage() for r in caplog.records]
    assert sum("[MEMPROFILE] snapshot" in m for m in messages) == 4
    assert sum("[MEMPROFILE] gauges" in m for m in messages) == 4
    snap = next(r for r in caplog.records if "snapshot" in r.getMessage())
    assert snap.memprofile["since_start"]


async def test_cycle_failure_disables_without_raising(tmp_path, caplog, monkeypatch):
    clock = FakeClock()

    def boom(self, gauges):
        raise OSError("disk full")

    monkeypatch.setattr(mp.MemProfiler, "snapshot_cycle", boom)
    settings = mp.MemProfileSettings(interval_s=1, gauge_interval_s=1, frames=1)
    await mp.run(
        tmp_path, settings, sleep=clock.sleep, monotonic=clock.monotonic, max_cycles=5
    )
    assert not tracemalloc.is_tracing()
    assert any("profiler disabled" in r.getMessage() for r in caplog.records)


async def test_start_failure_disables_without_raising(tmp_path, caplog):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    clock = FakeClock()
    await mp.run(
        blocker / "memprofile",
        mp.MemProfileSettings(frames=1),
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        max_cycles=3,
    )
    assert not tracemalloc.is_tracing()
    assert clock.now == 0.0  # loop never started
    assert any("start failed" in r.getMessage() for r in caplog.records)


def test_prune_reports_keeps_newest(tmp_path):
    for i in range(5):
        (tmp_path / f"memprofile-2026122{i}T000000-0000{i}.json").write_text("{}")
    (tmp_path / "baseline.snapshot").write_text("")
    mp.prune_reports(tmp_path, 2)
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "baseline.snapshot",
        "memprofile-20261223T000000-00003.json",
        "memprofile-20261224T000000-00004.json",
    ]


def test_registry_sources_resolve():
    """Guard against typos: every listed registry exists once its module is
    loaded (``bot`` and the lazily created codex manager are excluded)."""
    import importlib

    skipped = {"bot", "services.codex_app_server.manager"}
    for label, module_name, dotted in mp.REGISTRY_SOURCES:
        if module_name in skipped:
            continue
        importlib.import_module(module_name)
        assert mp._resolve(module_name, dotted) is not None, label
