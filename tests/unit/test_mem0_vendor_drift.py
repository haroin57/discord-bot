"""Issue #121: an installed llm_mem0 that differs from vendor/mem0-alpha is reported."""
import importlib.util
import logging
import shutil
import subprocess
import sys
import types
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
VENDOR = REPO / "vendor" / "mem0-alpha"


@pytest.fixture
def vendor_drift():
    # Imported lazily: services.mem0 runs its bootstrap on import, which must
    # not happen at collection time.
    from services.mem0 import vendor_drift
    return vendor_drift


def digest_module():
    spec = importlib.util.spec_from_file_location("td121", VENDOR / "llm_mem0" / "_tree_digest.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def vendor_copy(tmp_path):
    root = tmp_path / "src" / "vendor" / "mem0-alpha"
    shutil.copytree(VENDOR, root, ignore=shutil.ignore_patterns("build", "*.egg-info", "__pycache__"))
    return root


def install(monkeypatch, tmp_path, build_info=None):
    """Make ``import llm_mem0`` resolve to a fake installed package."""
    package = tmp_path / "site" / "llm_mem0"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    module = types.ModuleType("llm_mem0")
    module.__file__ = str(package / "__init__.py")
    monkeypatch.setitem(sys.modules, "llm_mem0", module)
    if build_info is None:
        # The fake module is not a package, so the submodule import fails.
        monkeypatch.delitem(sys.modules, "llm_mem0._build_info", raising=False)
    else:
        info = types.ModuleType("llm_mem0._build_info")
        info.__dict__.update(build_info)
        monkeypatch.setitem(sys.modules, "llm_mem0._build_info", info)
        module._build_info = info


def test_digest_ignores_caches_and_build_info(vendor_copy):
    td = digest_module()
    before = td.tree_digest(vendor_copy)
    (vendor_copy / "llm_mem0" / "__pycache__").mkdir()
    (vendor_copy / "llm_mem0" / "__pycache__" / "x.cpython-313.pyc").write_bytes(b"x")
    (vendor_copy / "llm_mem0" / "_build_info.py").write_text("SOURCE_DIGEST = 'x'\n")
    (vendor_copy / "PROVENANCE.md").write_text("docs only")
    assert td.tree_digest(vendor_copy) == before
    (vendor_copy / "llm_mem0" / "batch.py").write_text("# changed\n")
    assert td.tree_digest(vendor_copy) != before


def test_match(vendor_drift, monkeypatch, tmp_path, vendor_copy):
    digest = digest_module().tree_digest(vendor_copy)
    install(monkeypatch, tmp_path, {"SOURCE_DIGEST": digest, "VERSION": "v"})
    status = vendor_drift.compute_status(vendor_copy)
    assert status["ok"] and status["status"] == "match"


def test_stale_install_is_drift_and_logged(vendor_drift, monkeypatch, tmp_path, vendor_copy, caplog):
    monkeypatch.setattr(vendor_drift, "_status", None)
    install(monkeypatch, tmp_path, {"SOURCE_DIGEST": "0" * 64, "VERSION": "0.3.2+botquality.4"})
    with caplog.at_level(logging.INFO, logger=vendor_drift.log.name):
        status = vendor_drift.check_at_startup(vendor_copy)
    assert not status["ok"] and status["status"] == "vendor_drift"
    assert status["reason"] == "digest_mismatch"
    (record,) = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert "Mem0 vendor drift" in record.getMessage()
    assert "pip install --no-deps ./vendor/mem0-alpha" in record.getMessage()
    assert vendor_drift.status()["status"] == "vendor_drift"


def test_install_without_build_info_is_drift(vendor_drift, monkeypatch, tmp_path, vendor_copy):
    install(monkeypatch, tmp_path, None)
    status = vendor_drift.compute_status(vendor_copy)
    assert status["status"] == "vendor_drift" and status["reason"] == "build_info_missing"


def test_source_import_and_missing_vendor(vendor_drift, monkeypatch, tmp_path, vendor_copy):
    module = types.ModuleType("llm_mem0")
    module.__file__ = str(vendor_copy / "llm_mem0" / "__init__.py")
    monkeypatch.setitem(sys.modules, "llm_mem0", module)
    assert vendor_drift.compute_status(vendor_copy)["status"] == "source"
    assert vendor_drift.compute_status(tmp_path / "nowhere")["status"] == "unknown"


def test_health_reports_vendor_drift(vendor_drift, monkeypatch):
    from services import health
    monkeypatch.setattr(vendor_drift, "_status", {"ok": False, "status": "vendor_drift",
                                                  "reason": "digest_mismatch"})
    mem0 = health._with_vendor_status({"ok": True, "mode": "server"})
    assert mem0["ok"] is False and mem0["reason"] == "vendor_drift"
    assert mem0["vendor"]["status"] == "vendor_drift"
    monkeypatch.setattr(vendor_drift, "_status", None)
    assert health._with_vendor_status({"ok": True}) == {"ok": True}


def _setuptools_available():
    return importlib.util.find_spec("setuptools") is not None


@pytest.mark.skipif(not _setuptools_available(), reason="building a wheel needs setuptools")
def test_built_wheel_carries_source_digest(tmp_path, vendor_copy):
    subprocess.run([sys.executable, "-m", "pip", "wheel", "-q", "--no-deps", "--no-build-isolation",
                    "-w", str(tmp_path / "dist"), str(vendor_copy)], check=True)
    (wheel,) = (tmp_path / "dist").glob("*.whl")
    info = zipfile.ZipFile(wheel).read("llm_mem0/_build_info.py").decode()
    assert repr(digest_module().tree_digest(vendor_copy)) in info
    assert not (vendor_copy / "llm_mem0" / "_build_info.py").exists()  # source untouched
