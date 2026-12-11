"""Deploy-path release retention through the test-mode publisher (#123, ADR-0060)."""

from __future__ import annotations

import os
from pathlib import Path
import stat
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[2]
LIB = ROOT / "scripts" / "release_artifact_lib.sh"
PUBLISHER = ROOT / "scripts" / "release_publisher.sh"
WRAPPER = ROOT / "scripts" / "prune_release_generations.sh"


def sha(n: int) -> str:
    return str(n) * 40


@pytest.fixture
def release(tmp_path: Path):
    root = tmp_path / "releases" / "prod"
    generations = root / "generations"
    generations.mkdir(parents=True)
    for n in range(1, 6):
        generation = generations / sha(n)
        (generation / "src").mkdir(parents=True)
        (generation / "src" / "main.py").write_text("print()\n")
        (generation / "release.json").write_text(
            f'{{"created_at": "2026-09-0{n}T00:00:00+00:00"}}\n'
        )
        # Immutable like a published generation.
        for path in (generation / "src" / "main.py", generation / "src", generation):
            path.chmod(stat.S_IMODE(path.stat().st_mode) & ~0o222)
    (root / "current").symlink_to(f"generations/{sha(4)}")
    units = tmp_path / "units"
    dropin = units / "intervention-scheduler.service.d"
    dropin.mkdir(parents=True)
    (dropin / "80-offload-oneshot.conf").write_text(
        f"[Service]\nWorkingDirectory={generations}/{sha(1)}/src\n"
    )
    yield root, units
    for current, directories, _files in os.walk(tmp_path):
        for name in directories:
            path = Path(current) / name
            if not path.is_symlink():
                path.chmod(0o755)


def _env(root: Path, units: Path, **extra: str) -> dict[str, str]:
    return {
        **os.environ,
        "RELEASE_ROOT": str(root),
        "RELEASE_PUBLISHER": str(PUBLISHER),
        "RELEASE_PUBLISHER_USE_SUDO": "0",
        "RELEASE_GENERATION_OWNER_UID": str(os.getuid()),
        "RELEASE_TEST_PUBLISHER": "1",
        "RELEASE_RETENTION_UNIT_DIRS": str(units),
        **extra,
    }


def _prune(root: Path, units: Path, *protect: str, **extra: str):
    return subprocess.run(
        ["bash", "-c", 'set -euo pipefail; source "$LIB"; prune_release_generations "$@"',
         "prune", *protect],
        env=_env(root, units, LIB=str(LIB), **extra),
        text=True, capture_output=True, check=False,
    )


def _remaining(root: Path) -> set[str]:
    return {path.name for path in (root / "generations").iterdir()}


def test_prune_keeps_current_previous_and_unit_pinned(release):
    root, units = release
    result = _prune(root, units, sha(4), sha(2), RELEASE_RETAIN_GENERATIONS="2")
    assert result.returncode == 0, result.stderr
    assert _remaining(root) == {sha(4), sha(2), sha(1)}
    assert f"retention pruned {sha(5)}" in result.stdout
    assert f"retention pruned {sha(3)}" in result.stdout
    assert "pruned=2 failed=0" in result.stdout
    assert os.readlink(root / "current") == f"generations/{sha(4)}"


def test_prune_is_idempotent_and_respects_larger_count(release):
    root, units = release
    first = _prune(root, units, sha(4), RELEASE_RETAIN_GENERATIONS="3")
    assert first.returncode == 0, first.stderr
    # keep 3 = current(4) + newest others (5, 3); 1 pinned; 2 pruned.
    assert _remaining(root) == {sha(4), sha(5), sha(3), sha(1)}
    again = _prune(root, units, sha(4), RELEASE_RETAIN_GENERATIONS="3")
    assert "pruned=0 failed=0" in again.stdout
    assert _remaining(root) == {sha(4), sha(5), sha(3), sha(1)}


def test_dry_run_deletes_nothing(release):
    root, units = release
    before = _remaining(root)
    result = _prune(root, units, sha(4), RELEASE_PRUNE_DRY_RUN="1")
    assert result.returncode == 0, result.stderr
    assert _remaining(root) == before
    assert f"DRY-RUN would prune {sha(3)}" in result.stdout
    assert "dry_run=1" in result.stdout


def test_invalid_config_skips_without_failing_the_deploy(release):
    root, units = release
    before = _remaining(root)
    for extra in ({"RELEASE_RETAIN_GENERATIONS": "0"}, {"RELEASE_PRUNE_DRY_RUN": "yes"}):
        result = _prune(root, units, **extra)
        assert result.returncode == 0
        assert "prune skipped" in result.stderr
    assert _remaining(root) == before


def _publisher_prune(root: Path, units: Path, target: str):
    return subprocess.run(
        [str(PUBLISHER), "prune", target, str(root), str(os.getuid())],
        env={**os.environ, "RELEASE_PUBLISHER_TEST_MODE": "1",
             "RELEASE_PUBLISHER_TEST_UNIT_DIRS": str(units)},
        text=True, capture_output=True, check=False,
    )


def test_publisher_refuses_current_and_unit_pinned_regardless_of_plan(release):
    root, units = release
    current = _publisher_prune(root, units, sha(4))
    assert current.returncode == 4
    assert "current generation" in current.stderr
    pinned = _publisher_prune(root, units, sha(1))
    assert pinned.returncode == 4
    assert "referenced by systemd unit" in pinned.stderr
    traversal = _publisher_prune(root, units, "../prod")
    assert traversal.returncode == 4
    assert _remaining(root) == {sha(n) for n in range(1, 6)}


def test_publisher_sweeps_interrupted_prune_leftovers(release):
    root, units = release
    leftover = root / "generations" / f".{sha(9)}.pruning.42"
    (leftover / "src").mkdir(parents=True)
    leftover.chmod(0o555)
    result = _publisher_prune(root, units, sha(3))
    assert result.returncode == 0, result.stderr
    assert _remaining(root) == {sha(n) for n in (1, 2, 4, 5)}


def test_old_publisher_without_prune_is_a_warning(release, tmp_path: Path):
    root, units = release
    old = tmp_path / "old-publisher.sh"
    old.write_text("#!/usr/bin/env bash\necho usage >&2\nexit 2\n")
    old.chmod(0o755)
    result = _prune(root, units, sha(4), RELEASE_PUBLISHER=str(old))
    assert result.returncode == 0
    assert "has no prune command" in result.stderr
    assert _remaining(root) == {sha(n) for n in range(1, 6)}


def test_wrapper_takes_lock_and_protects_rollback_pin(release, tmp_path: Path):
    root, units = release
    # validate_release_publisher rejects a publisher inside the checkout.
    publisher = tmp_path / "publisher.sh"
    publisher.write_bytes(PUBLISHER.read_bytes())
    publisher.chmod(0o755)
    state = tmp_path / "deploy-state"
    state.mkdir()
    (state / "rollback.pin").write_text(f"target_sha={sha(2)}\ntag=t\n")
    env = _env(root, units, DEPLOY_STATE_DIR=str(state), RELEASE_PUBLISHER=str(publisher))

    dry = subprocess.run([str(WRAPPER), "prod", "--dry-run"], env=env,
                         text=True, capture_output=True, check=False)
    assert dry.returncode == 0, dry.stderr
    assert f"retention keep {sha(2)[:12]} (protected)" in dry.stdout
    assert _remaining(root) == {sha(n) for n in range(1, 6)}

    (state / "activation.json").write_text("{}")
    blocked = subprocess.run([str(WRAPPER), "prod"], env=env,
                             text=True, capture_output=True, check=False)
    assert blocked.returncode == 1
    assert "activation transaction" in blocked.stderr
    (state / "activation.json").unlink()

    applied = subprocess.run([str(WRAPPER), "prod"], env=env,
                             text=True, capture_output=True, check=False)
    assert applied.returncode == 0, applied.stderr
    assert _remaining(root) == {sha(4), sha(2), sha(1)}


@pytest.mark.parametrize("hold", ["cwd", "maps"])
def test_publisher_refuses_generation_used_by_live_process(release, tmp_path: Path, hold):
    root, units = release
    target = root / "generations" / sha(3)
    script = (
        "import mmap, sys, time\n"
        "f = open(sys.argv[1], 'rb')\n"
        "m = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)\n"
        "f.close()\n"
        "print('ready', flush=True)\n"
        "time.sleep(60)\n"
    )
    if hold == "cwd":
        command = ["python3", "-c", "print('ready', flush=True); import time; time.sleep(60)"]
        cwd = target / "src"
    else:
        command = ["python3", "-c", script, str(target / "src" / "main.py")]
        cwd = tmp_path
    holder = subprocess.Popen(command, cwd=cwd, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout is not None and holder.stdout.readline() == "ready\n"
        refused = _publisher_prune(root, units, sha(3))
        assert refused.returncode == 4
        assert "in use by a live process" in refused.stderr
        assert f"pid {holder.pid} {hold}" in refused.stderr
        assert target.is_dir()
    finally:
        holder.kill()
        holder.wait()
    released = _publisher_prune(root, units, sha(3))
    assert released.returncode == 0, released.stderr
    assert not target.exists()
