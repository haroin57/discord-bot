"""mcp_mem0_server.py imports on both Mem0 paths (regression from #135, found by #144).

With MEM0_ALPHA_ENABLED=1, services.mem0.format is aliased to llm_mem0.format,
which has no ASSOC_PREFIX; the bot's stdio mem0 MCP must still start. Each case
runs in a fresh interpreter because the alias is installed at import time.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

PROBE = """
import sys
import mcp_mem0_server as m
import services.mem0.format as fmt
assert m.ASSOC_PREFIX == "関連: ", m.ASSOC_PREFIX
print(fmt.__name__)
print(m._format_for_mcp([{"memory": "direct"}, {"memory": "linked", "_assoc": True}]))
"""


@pytest.mark.parametrize(("alpha", "format_module"), [("1", "llm_mem0.format"), ("0", "services.mem0.format")])
def test_mcp_mem0_server_imports_with_and_without_alpha(tmp_path, alpha, format_module):
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "PYTHONPATH": os.pathsep.join([str(ROOT / "vendor" / "mem0-alpha"), str(ROOT)]),
        "PYTHON_DOTENV_DISABLED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "MEM0_ALPHA_ENABLED": alpha,
        "BOT_STATE_DIR": str(tmp_path / "state"),
        "DISCORD_TOKEN": "dummy",
        "ADMIN_USER_IDS": "1234567890",
        "ANTHROPIC_API_KEY": "dummy",
        "OPENAI_API_KEY": "dummy",
        "GOOGLE_AI_API_KEY": "dummy",
    }
    result = subprocess.run(
        [sys.executable, "-c", PROBE], cwd=tmp_path, env=env,
        capture_output=True, text=True, timeout=120, check=False,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    lines = result.stdout.splitlines()
    assert format_module in lines
    assert "- direct" in lines
    assert "- 関連: linked" in lines
