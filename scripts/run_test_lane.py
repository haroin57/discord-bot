#!/usr/bin/env python3
"""Run one Phase 4 pytest lane with a stable marker expression."""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
TEST_ROOT = REPO_ROOT / "tests"


@dataclass(frozen=True)
class Lane:
    expression: str
    collect_all_first: bool = False
    # Extra PYTHONPATH entries (repo-relative), prepended for the pytest run.
    pythonpath: tuple[str, ...] = ()
    paths: tuple[str, ...] = ("tests",)


# The Mem0 E2E lane runs the vendored Mem0 alpha from this checkout, never a
# stale copy installed in the interpreter (ADR-0068).
_MEM0_E2E_PATHS = ("tests/integration/mem0_e2e",)

LANES = {
    "collection-contract": Lane("contract", collect_all_first=True),
    "unit-fast": Lane("unit"),
    "characterization": Lane("characterization"),
    "integration": Lane("integration and not mem0_e2e and not mem0_live"),
    "mem0-e2e": Lane("integration and mem0_e2e and not mem0_live",
                     pythonpath=("vendor/mem0-alpha",), paths=_MEM0_E2E_PATHS),
    "mem0-e2e-live": Lane("integration and mem0_live",
                          pythonpath=("vendor/mem0-alpha",), paths=_MEM0_E2E_PATHS),
    "legacy": Lane("legacy"),
    "offline-eval": Lane("eval"),
}


def _pytest_command(*args: str) -> list[str]:
    return [
        sys.executable,
        "-m",
        "pytest",
        "-o",
        "addopts=--strict-markers",
        *args,
    ]


def _run(command: list[str], pythonpath: tuple[str, ...] = ()) -> int:
    env = None
    if pythonpath:
        env = dict(os.environ)
        entries = [str(REPO_ROOT / entry) for entry in pythonpath]
        if env.get("PYTHONPATH"):
            entries.append(env["PYTHONPATH"])
        env["PYTHONPATH"] = os.pathsep.join(entries)
    completed = subprocess.run(command, cwd=REPO_ROOT, check=False, env=env)
    return completed.returncode


def _worker_count(value: str) -> str:
    if value == "auto" or re.fullmatch(r"[1-9][0-9]*", value):
        return value
    raise argparse.ArgumentTypeError("workers must be 'auto' or a positive integer")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lane", choices=LANES)
    parser.add_argument(
        "--workers",
        default=None,
        type=_worker_count,
        help="pytest-xdist worker count, for example 'auto' or '2'",
    )
    parser.add_argument(
        "--collect-only",
        action="store_true",
        help="collect the fixed lane without executing it",
    )
    args = parser.parse_args(argv)
    lane = LANES[args.lane]

    if lane.collect_all_first:
        status = _run(_pytest_command("--collect-only", "-qq", str(TEST_ROOT)))
        if status:
            return status

    selected = ["-q", "-m", lane.expression, *(str(REPO_ROOT / p) for p in lane.paths)]
    if args.workers:
        selected.extend(("-n", args.workers))
    if args.collect_only:
        selected.append("--collect-only")
    command = _pytest_command(*selected)
    return _run(command, lane.pythonpath) if lane.pythonpath else _run(command)


if __name__ == "__main__":
    raise SystemExit(main())
