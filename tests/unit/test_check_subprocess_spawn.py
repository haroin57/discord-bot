from __future__ import annotations

from pathlib import Path

import pytest

from scripts import check_subprocess_spawn as guard


def _scopes(tmp_path: Path, source: str) -> set[tuple[str, str]]:
    (tmp_path / "mod.py").write_text(source, encoding="utf-8")
    return {(f.scope, f.name) for f in guard.scan(tmp_path)}


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            "import asyncio\nasync def f():\n"
            "    await asyncio.create_subprocess_exec('rg')\n",
            ("f", "create_subprocess_exec"),
        ),
        (
            "import asyncio as aio\nclass C:\n    async def run(self):\n"
            "        await aio.create_subprocess_shell('ls | cat')\n",
            ("C.run", "create_subprocess_shell"),
        ),
        (
            "from asyncio import create_subprocess_exec as spawn\n",
            ("<module>", "from asyncio import create_subprocess_exec"),
        ),
        (
            "import asyncio\nspawn = asyncio.create_subprocess_exec\n",
            ("<module>", "create_subprocess_exec"),
        ),
    ],
)
def test_scan_detects_direct_spawns(tmp_path, source, expected):
    assert expected in _scopes(tmp_path, source)


def test_scan_ignores_runner_calls_and_tests_dir(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text(
        "import asyncio\nasyncio.create_subprocess_exec('x')\n", encoding="utf-8"
    )
    assert not _scopes(
        tmp_path,
        "from services.claude_api.subprocess_runner import run_subprocess\n"
        "async def f():\n    await run_subprocess(['rg'], deadline=1, env={},"
        " cwd=None, label='x')\n",
    )


def test_main_fails_on_violation(tmp_path, capsys):
    (tmp_path / "mod.py").write_text(
        "import asyncio\nasync def f():\n    await asyncio.create_subprocess_exec('rg')\n",
        encoding="utf-8",
    )
    assert guard.main(tmp_path) == 1
    assert "mod.py:3: create_subprocess_exec in f" in capsys.readouterr().err


def test_repository_passes_with_current_allow_list():
    assert guard.main() == 0
