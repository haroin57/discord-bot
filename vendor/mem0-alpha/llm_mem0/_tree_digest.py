"""Content digest of the package source tree (stdlib only, no package imports).

``setup.py`` bakes this digest into ``llm_mem0/_build_info.py`` when a wheel
is built, and a host can recompute it over its checked-out source to detect
an installed package that no longer matches that source (vendor drift). The
version string cannot do this: the source can change without a version bump.

Kept free of relative imports so it can be loaded by file path from a source
tree, before (or without) the package being installed.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

ALGORITHM = "mem0-alpha-tree-v1"
# Generated at build time; never part of the digest it records.
BUILD_INFO_NAME = "_build_info.py"


def source_files(root: str | Path) -> list[Path]:
    """Every file that shapes the built package, sorted by relative path.

    Packaging config plus the ``llm_mem0`` sources and package data. Caches,
    bytecode and the generated build-info module are excluded, so a
    checkout's ``__pycache__`` or an untracked editor file does not count.
    """
    root = Path(root)
    files = [root / name for name in ("pyproject.toml", "setup.py") if (root / name).is_file()]
    package = root / "llm_mem0"
    for path in package.rglob("*"):
        if not path.is_file() or "__pycache__" in path.relative_to(package).parts:
            continue
        if (path.suffix == ".py" and path.name != BUILD_INFO_NAME) or path.name == "py.typed":
            files.append(path)
    return sorted(files, key=lambda p: p.relative_to(root).as_posix())


def tree_digest(root: str | Path) -> str:
    """SHA-256 over ``<relative path>\\0<file sha256>\\n`` for :func:`source_files`."""
    root = Path(root)
    outer = hashlib.sha256()
    for path in source_files(root):
        inner = hashlib.sha256(path.read_bytes()).hexdigest()
        outer.update(f"{path.relative_to(root).as_posix()}\0{inner}\n".encode())
    return outer.hexdigest()
