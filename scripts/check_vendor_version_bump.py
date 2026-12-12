#!/usr/bin/env python3
"""Fail when vendor/mem0-alpha changed without a version bump (issue #121).

The deployed llm_mem0 is only reinstalled/recognized as new when its version
changes, and a same-version reinstall is indistinguishable in dist-info. So
any change to the packaged source (as defined by llm_mem0/_tree_digest.py)
must raise the version: the ``+botquality.N`` local part, or the public part.

Usage: check_vendor_version_bump.py <base-ref> [<head-ref>=HEAD]
"""

from __future__ import annotations

import importlib.util
import io
import re
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from pathlib import Path

VENDOR = "vendor/mem0-alpha"
REPO = Path(__file__).resolve().parents[1]
_VERSION = re.compile(r"^(\d+(?:\.\d+)*)(?:\+botquality\.(\d+))?$")


def _git(*args: str) -> bytes:
    return subprocess.run(["git", *args], cwd=REPO, check=True, capture_output=True).stdout


def _extract(ref: str, dest: Path) -> Path | None:
    """Materialize ``ref:vendor/mem0-alpha`` under ``dest``; None if absent.

    An unresolvable ref is an error, never "absent": a wrong base must not
    make the check pass vacuously.
    """
    try:
        _git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    except subprocess.CalledProcessError:
        raise SystemExit(f"ERROR: cannot resolve git ref {ref!r}") from None
    try:
        _git("cat-file", "-e", f"{ref}:{VENDOR}")
    except subprocess.CalledProcessError:
        return None
    archive = _git("archive", "--format=tar", ref, VENDOR)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(dest, filter="data")
    return dest / VENDOR


def _digest_module():
    spec = importlib.util.spec_from_file_location(
        "_vendor_tree_digest", REPO / VENDOR / "llm_mem0" / "_tree_digest.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def parse_version(text: str) -> tuple[tuple[int, ...], int]:
    match = _VERSION.match(text.strip())
    if not match:
        raise ValueError(f"unsupported vendor version {text!r} (expected X.Y.Z+botquality.N)")
    return tuple(int(p) for p in match.group(1).split(".")), int(match.group(2) or 0)


def _version(root: Path) -> str:
    return tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]


def check(base_ref: str, head_ref: str = "HEAD") -> tuple[bool, str]:
    digest = _digest_module()  # the head's definition of "packaged source"
    with tempfile.TemporaryDirectory() as tmp:
        base = _extract(base_ref, Path(tmp) / "base")
        head = _extract(head_ref, Path(tmp) / "head")
        if head is None:
            return True, f"{VENDOR} absent at {head_ref}; nothing to check"
        if base is None:
            return True, f"{VENDOR} is new at {head_ref}"
        if digest.tree_digest(base) == digest.tree_digest(head):
            return True, f"{VENDOR} packaged source unchanged"
        old, new = _version(base), _version(head)
        if parse_version(new) <= parse_version(old):
            return False, (f"{VENDOR} packaged source changed but version {new!r} is not "
                           f"greater than {old!r}: bump the +botquality.N local part "
                           "(and update SNAPSHOT.sha256 / PROVENANCE.md)")
        return True, f"{VENDOR} changed with version bump {old} -> {new}"


def main(argv: list[str]) -> int:
    if not 2 <= len(argv) <= 3:
        print(__doc__, file=sys.stderr)
        return 2
    ok, message = check(*argv[1:])
    print(("OK: " if ok else "ERROR: ") + message, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
