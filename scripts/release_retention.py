#!/usr/bin/env python3
"""Plan which immutable release generations may be pruned (issue #123).

The planner is read-only: it decides, the root-owned release publisher
(`release_publisher.sh prune`) deletes and re-checks the hard safety rules on
its own.  Stdlib only, because deploy runs it with /usr/bin/python3 before any
release venv exists.

Retention rule (ADR-0062):
- ``--keep N`` rotation slots.  The generation ``current`` points to and every
  ``--protect`` SHA (the rollback target of the deploy that just finished) take
  slots first; remaining slots go to the newest other generations by
  ``release.json`` ``created_at`` (directory mtime as fallback).
- Generations referenced by an installed systemd unit or drop-in (e.g. the
  scheduler drop-ins pinned at 19ccb84) are always kept and do not use a slot.
- Unit files this (unprivileged) planner cannot read are reported and
  skipped; the root publisher repeats the unit-reference check with full read
  access and refuses to delete a referenced generation, so a skipped file can
  only turn a deletion into a logged refusal, never into a wrong deletion.

Usage:
  release_retention.py plan --release-root /var/lib/discord-bot-releases/prod \
      --keep 2 [--protect SHA]... [--unit-dir DIR]... [--json]
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sys

SHA_RE = re.compile(r"[0-9a-f]{40}")
DEFAULT_UNIT_DIRS = (
    "/etc/systemd/system",
    "/run/systemd/system",
    "/usr/local/lib/systemd/system",
    "/usr/lib/systemd/system",
)
UNIT_SUFFIXES = (".service", ".timer", ".socket", ".path", ".mount", ".conf")


class RetentionError(Exception):
    """The plan cannot be computed safely; prune nothing."""


@dataclass(frozen=True)
class Generation:
    sha: str
    created_at: float


@dataclass
class Plan:
    keep: dict[str, str] = field(default_factory=dict)
    delete: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {"keep": dict(self.keep), "delete": list(self.delete)}


def _created_at(path: Path) -> float:
    try:
        payload = json.loads((path / "release.json").read_text(encoding="utf-8"))
        return datetime.fromisoformat(str(payload["created_at"])).timestamp()
    except (OSError, ValueError, KeyError, TypeError):
        return path.lstat().st_mtime


def list_generations(generations_root: Path) -> list[Generation]:
    generations = []
    for entry in generations_root.iterdir():
        # Leftover ".<sha>.pruning.*" directories and anything that is not a
        # plain SHA-named directory are never planning candidates.
        if not SHA_RE.fullmatch(entry.name) or entry.is_symlink() or not entry.is_dir():
            continue
        generations.append(Generation(entry.name, _created_at(entry)))
    return generations


def current_target(current_link: Path) -> str | None:
    if not current_link.is_symlink():
        return None
    target = os.readlink(current_link)
    match = re.fullmatch(r"generations/([0-9a-f]{40})", target)
    if match is None:
        raise RetentionError(f"current points outside generations/: {target}")
    return match.group(1)


def _unit_files(unit_dir: Path):
    for current, _directories, files in os.walk(unit_dir, followlinks=False):
        for name in files:
            if name.endswith(UNIT_SUFFIXES):
                yield Path(current) / name


def unit_pinned(
    generations_root: Path, unit_dirs: list[Path], unreadable: list[str] | None = None
) -> dict[str, str]:
    """Return {sha: unit file} for generations referenced by systemd units."""
    pattern = re.compile(re.escape(str(generations_root)) + r"/([0-9a-f]{40})(?![0-9a-f])")
    pinned: dict[str, str] = {}
    for unit_dir in unit_dirs:
        if not unit_dir.is_dir():
            continue
        for path in _unit_files(unit_dir):
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except FileNotFoundError:
                # Dangling unit symlinks (e.g. masked or removed targets).
                continue
            except OSError:
                if unreadable is not None:
                    unreadable.append(str(path))
                continue
            for match in pattern.finditer(text):
                pinned.setdefault(match.group(1), str(path))
    return pinned


def plan_prune(
    generations: list[Generation],
    *,
    keep: int,
    current: str | None,
    protect: list[str],
    pinned: dict[str, str],
) -> Plan:
    if keep < 1:
        raise RetentionError("keep must be at least 1 (the current generation)")
    known = {generation.sha for generation in generations}
    plan = Plan()
    slots = 0
    if current is not None:
        if current not in known:
            raise RetentionError(f"current generation {current} is missing")
        plan.keep[current] = "current"
        slots += 1
    for sha in protect:
        if sha in known and sha not in plan.keep:
            plan.keep[sha] = "protected"
            slots += 1
    for sha, unit in pinned.items():
        if sha in known and sha not in plan.keep:
            plan.keep[sha] = f"pinned by {unit}"
    newest_first = sorted(generations, key=lambda g: (g.created_at, g.sha), reverse=True)
    for generation in newest_first:
        if generation.sha in plan.keep:
            continue
        if slots < keep:
            plan.keep[generation.sha] = "retained"
            slots += 1
        else:
            plan.delete.append(generation.sha)
    return plan


def build_plan(
    release_root: Path,
    *,
    keep: int,
    protect: list[str],
    unit_dirs: list[Path],
    unreadable: list[str] | None = None,
) -> Plan:
    generations_root = release_root / "generations"
    for sha in protect:
        if not SHA_RE.fullmatch(sha):
            raise RetentionError(f"invalid protected SHA: {sha!r}")
    return plan_prune(
        list_generations(generations_root),
        keep=keep,
        current=current_target(release_root / "current"),
        protect=protect,
        pinned=unit_pinned(generations_root, unit_dirs, unreadable),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    plan_parser = sub.add_parser("plan", help="print keep/delete decisions (read-only)")
    plan_parser.add_argument("--release-root", required=True, type=Path)
    plan_parser.add_argument("--keep", required=True, type=int)
    plan_parser.add_argument("--protect", action="append", default=[])
    plan_parser.add_argument(
        "--unit-dir",
        action="append",
        type=Path,
        help=f"systemd unit directory to scan (default: {' '.join(DEFAULT_UNIT_DIRS)})",
    )
    plan_parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    unit_dirs = args.unit_dir or [Path(path) for path in DEFAULT_UNIT_DIRS]
    unreadable: list[str] = []
    try:
        plan = build_plan(
            args.release_root,
            keep=args.keep,
            protect=args.protect,
            unit_dirs=unit_dirs,
            unreadable=unreadable,
        )
    except (RetentionError, OSError) as exc:
        print(f"[retention] refusing to plan: {exc}", file=sys.stderr)
        return 3
    for path in unreadable:
        print(
            f"[retention] WARN: unit file unreadable, publisher re-checks it: {path}",
            file=sys.stderr,
        )
    if args.json:
        print(json.dumps(plan.as_dict(), sort_keys=True))
    else:
        for sha, reason in plan.keep.items():
            print(f"keep {sha} {reason}")
        for sha in plan.delete:
            print(f"delete {sha}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
