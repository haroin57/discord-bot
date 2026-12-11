"""Detect an installed llm_mem0 that does not match vendor/mem0-alpha (issue #121).

2026-12-01: #104 was deployed but the vendored package was not reinstalled, so
bot_record called ``retry_batch(deterministic=...)`` on the old signature and
retry persistence failed 821 times over 15 hours. The dist-info version was
unchanged, so only the content can tell the two apart.

The wheel build (vendor/mem0-alpha/setup.py) bakes the source digest into
``llm_mem0._build_info``. At startup we recompute the digest over this
checkout's vendor/mem0-alpha with the checkout's own ``_tree_digest.py`` and
compare. The result is cached for /ready (``subsystems.mem0.vendor``).
"""

from __future__ import annotations

import importlib.util
import logging
import threading
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

VENDOR_ROOT = Path(__file__).resolve().parents[2] / "vendor" / "mem0-alpha"
REINSTALL_HINT = "pip install --no-deps ./vendor/mem0-alpha"

_lock = threading.Lock()
_status: dict[str, Any] | None = None


def _load_source_digest(root: Path):
    spec = importlib.util.spec_from_file_location(
        "_vendor_mem0_alpha_tree_digest", root / "llm_mem0" / "_tree_digest.py")
    if spec is None or spec.loader is None:
        raise ImportError("vendor _tree_digest.py is not loadable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _source_version(root: Path) -> str | None:
    import tomllib
    try:
        with open(root / "pyproject.toml", "rb") as fh:
            return tomllib.load(fh)["project"]["version"]
    except (OSError, KeyError, ValueError):
        return None


def compute_status(root: Path = VENDOR_ROOT) -> dict[str, Any]:
    """Compare the importable llm_mem0 with the vendored source at ``root``.

    ``status`` is ``match``, ``vendor_drift`` (``ok`` False), ``source``
    (llm_mem0 is imported straight from the vendored source, e.g. tests with
    PYTHONPATH), or ``unknown`` (no vendored source to compare against).
    """
    root = Path(root)
    if not (root / "llm_mem0" / "_tree_digest.py").is_file():
        return {"ok": True, "status": "unknown", "reason": "vendor_source_missing"}
    import llm_mem0
    origin = Path(llm_mem0.__file__).resolve().parent
    if origin == (root / "llm_mem0").resolve():
        return {"ok": True, "status": "source"}
    expected = _load_source_digest(root).tree_digest(root)
    status: dict[str, Any] = {
        "ok": True, "status": "match",
        "expected_version": _source_version(root), "expected_digest": expected[:12],
    }
    try:
        from llm_mem0 import _build_info
    except ImportError:
        # Built before #121, or not from vendor/mem0-alpha at all.
        return {**status, "ok": False, "status": "vendor_drift", "reason": "build_info_missing",
                "installed_version": _installed_version()}
    installed = str(getattr(_build_info, "SOURCE_DIGEST", ""))
    status.update(installed_version=getattr(_build_info, "VERSION", None),
                  installed_digest=installed[:12])
    if installed != expected:
        status.update(ok=False, status="vendor_drift", reason="digest_mismatch")
    return status


def _installed_version() -> str | None:
    from importlib import metadata
    try:
        return metadata.version("mem0-alpha")
    except metadata.PackageNotFoundError:
        return None


def check_at_startup(root: Path = VENDOR_ROOT) -> dict[str, Any]:
    """Compute, cache and log the drift status once; ERROR on drift."""
    global _status
    try:
        result = compute_status(root)
    except Exception as exc:
        log.warning("Mem0 vendor drift check failed: %s", type(exc).__name__, exc_info=True)
        result = {"ok": True, "status": "unknown", "reason": f"check_failed:{type(exc).__name__}"}
    with _lock:
        _status = result
    if result["status"] == "vendor_drift":
        log.error(
            "Mem0 vendor drift: installed llm_mem0 (version=%s digest=%s) does not match "
            "vendor/mem0-alpha (version=%s digest=%s) reason=%s; reinstall with `%s`",
            result.get("installed_version"), result.get("installed_digest", "-"),
            result.get("expected_version"), result.get("expected_digest"),
            result.get("reason"), REINSTALL_HINT,
        )
    elif result["status"] == "match":
        log.info("Mem0 vendor check: installed llm_mem0 matches vendor/mem0-alpha (%s)",
                 result.get("expected_version"))
    return result


def status() -> dict[str, Any] | None:
    """The startup result, or None if the alpha bootstrap never ran the check."""
    with _lock:
        return None if _status is None else dict(_status)
