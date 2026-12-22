"""Issue #121: CI rejects a vendor/mem0-alpha change without a version bump."""
import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_vendor_version_bump.py"


@pytest.fixture(scope="module")
def checker():
    spec = importlib.util.spec_from_file_location("check_vendor_version_bump", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_version_ordering(checker):
    parse = checker.parse_version
    assert parse("0.3.2+botquality.5") > parse("0.3.2+botquality.4")
    assert parse("0.3.2+botquality.10") > parse("0.3.2+botquality.9")
    assert parse("0.3.3") > parse("0.3.2+botquality.9")
    assert parse("0.3.2+botquality.4") == parse("0.3.2+botquality.4")
    with pytest.raises(ValueError):
        parse("0.3.2+local.1")


def _fake_trees(checker, monkeypatch, tmp_path, *, changed, versions):
    trees = {}
    for ref, version in zip(("base", "head"), versions):
        root = tmp_path / ref
        (root / "llm_mem0").mkdir(parents=True)
        (root / "pyproject.toml").write_text(f'[project]\nversion = "{version}"\n')
        (root / "llm_mem0" / "batch.py").write_text("x = 2\n" if changed and ref == "head" else "x = 1\n")
        trees[ref] = root
    monkeypatch.setattr(checker, "_extract", lambda ref, dest: trees[ref])


@pytest.mark.parametrize("changed,versions,ok", [
    (False, ("0.3.2+botquality.4", "0.3.2+botquality.4"), True),
    (True, ("0.3.2+botquality.4", "0.3.2+botquality.4"), False),
    (True, ("0.3.2+botquality.4", "0.3.2+botquality.3"), False),
    (True, ("0.3.2+botquality.4", "0.3.2+botquality.6"), True),
])
def test_change_requires_bump(checker, monkeypatch, tmp_path, changed, versions, ok):
    _fake_trees(checker, monkeypatch, tmp_path, changed=changed, versions=versions)
    passed, message = checker.check("base", "head")
    assert passed is ok, message
    if not ok:
        assert "+botquality.N" in message
