"""Release-generation retention planner (issue #123, ADR-0060)."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import sys

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "release_retention.py"


@pytest.fixture
def rr(monkeypatch):
    spec = importlib.util.spec_from_file_location("release_retention_test", _SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def sha(n: int) -> str:
    return f"{n:040x}"


def gens(rr, *ages: tuple[int, float]):
    return [rr.Generation(sha(n), created) for n, created in ages]


def test_keeps_current_and_newest_up_to_count(rr):
    plan = rr.plan_prune(
        gens(rr, (1, 10), (2, 20), (3, 30), (4, 40)),
        keep=2, current=sha(4), protect=[], pinned={},
    )
    assert plan.keep == {sha(4): "current", sha(3): "retained"}
    assert plan.delete == [sha(2), sha(1)]


def test_current_is_kept_even_when_oldest(rr):
    # dev today: current points at a September build while newer ones exist.
    plan = rr.plan_prune(
        gens(rr, (1, 10), (2, 20), (3, 30), (4, 40)),
        keep=2, current=sha(1), protect=[], pinned={},
    )
    assert set(plan.keep) == {sha(1), sha(4)}
    assert sha(1) not in plan.delete


def test_protected_rollback_target_takes_the_second_slot(rr):
    # The rollback target may be older than a generation built and abandoned
    # by an earlier failed deploy; the deploy passes it explicitly.
    plan = rr.plan_prune(
        gens(rr, (1, 10), (2, 20), (3, 30), (4, 40)),
        keep=2, current=sha(4), protect=[sha(1)], pinned={},
    )
    assert plan.keep == {sha(4): "current", sha(1): "protected"}
    assert plan.delete == [sha(3), sha(2)]


def test_unit_pinned_generation_is_kept_without_using_a_slot(rr):
    plan = rr.plan_prune(
        gens(rr, (1, 10), (2, 20), (3, 30), (4, 40)),
        keep=2, current=sha(4), protect=[], pinned={sha(1): "x.service.d/80.conf"},
    )
    assert plan.keep[sha(1)] == "pinned by x.service.d/80.conf"
    assert plan.keep[sha(3)] == "retained"
    assert plan.delete == [sha(2)]


@pytest.mark.parametrize("keep", [1, 2, 3, 5])
def test_respects_configured_count(rr, keep: int):
    generations = gens(rr, *[(n, float(n)) for n in range(1, 7)])
    plan = rr.plan_prune(generations, keep=keep, current=sha(6), protect=[], pinned={})
    assert len(plan.keep) == keep
    assert len(plan.delete) == 6 - keep
    assert sha(6) in plan.keep


def test_rejects_unsafe_inputs(rr):
    with pytest.raises(rr.RetentionError):
        rr.plan_prune(gens(rr, (1, 1)), keep=0, current=sha(1), protect=[], pinned={})
    with pytest.raises(rr.RetentionError, match="missing"):
        rr.plan_prune(gens(rr, (1, 1)), keep=2, current=sha(9), protect=[], pinned={})


def _generation(root: Path, n: int, created: str | None) -> Path:
    path = root / "generations" / sha(n)
    (path / "src").mkdir(parents=True)
    if created is not None:
        (path / "release.json").write_text(json.dumps({"created_at": created}))
    return path


def test_build_plan_reads_disk_layout_and_units(rr, tmp_path: Path):
    root = tmp_path / "prod"
    _generation(root, 1, "2026-09-09T13:50:00+00:00")
    _generation(root, 2, "2026-09-10T06:19:00+00:00")
    _generation(root, 3, "2026-10-12T15:04:00+00:00")
    no_metadata = _generation(root, 4, None)
    os.utime(no_metadata, (0, 0))  # mtime fallback: oldest
    (root / "generations" / f".{sha(5)}.pruning.123").mkdir()
    (root / "generations" / "not-a-sha").mkdir()
    (root / "current").symlink_to(f"generations/{sha(3)}")
    units = tmp_path / "units"
    dropin = units / "vi-signal-scheduler.service.d"
    dropin.mkdir(parents=True)
    (dropin / "80-offload-oneshot.conf").write_text(
        f"[Service]\nWorkingDirectory={root}/generations/{sha(1)}/src\n"
    )
    # A dev-path reference must not pin the prod generation of the same SHA.
    (units / "other.service").write_text(
        f"ExecStart={tmp_path}/dev/generations/{sha(2)}/venv/bin/python\n"
    )

    plan = rr.build_plan(root, keep=2, protect=[], unit_dirs=[units])

    assert plan.keep[sha(3)] == "current"
    assert plan.keep[sha(1)].startswith("pinned by ")
    assert plan.keep[sha(2)] == "retained"
    assert plan.delete == [sha(4)]


def test_cli_plan_output(rr, tmp_path: Path, capsys):
    root = tmp_path / "dev"
    _generation(root, 1, "2026-01-01T00:00:00+00:00")
    _generation(root, 2, "2026-01-02T00:00:00+00:00")
    (root / "current").symlink_to(f"generations/{sha(2)}")
    empty_units = tmp_path / "units"
    empty_units.mkdir()

    rc = rr.main([
        "plan", "--release-root", str(root), "--keep", "1",
        "--unit-dir", str(empty_units), "--json",
    ])
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == {
        "keep": {sha(2): "current"}, "delete": [sha(1)],
    }

    (root / "current").unlink()
    (root / "current").symlink_to("/etc")
    assert rr.main(["plan", "--release-root", str(root), "--keep", "1",
                    "--unit-dir", str(empty_units)]) == 3
