"""Process, environment and polling helpers for the Mem0 E2E lane (ADR-0068)."""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[2]
VENDOR_ALPHA = REPO_ROOT / "vendor" / "mem0-alpha"
BOOT_DIR = HERE / "_boot"

HAROIN_ID = "573489206240870410"
B0NCHICHI_ID = "1037285234200297522"
PRODUCTION_PATHS = ("/home/ubuntu/discord-bot/", "/home/ubuntu/discord-bot-kanae-prod/")


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


_DISCORD_EPOCH_MS = 1420070400000
_SNOWFLAKE_SEQ = itertools.count(uuid.uuid4().int % 4096)


def snowflake() -> str:
    """A fresh Discord snowflake for "now" (unique per call and per process)."""
    millis = int(time.time() * 1000) - _DISCORD_EPOCH_MS
    worker = (os.getpid() % 1024) << 12
    return str((millis << 22) | worker | (next(_SNOWFLAKE_SEQ) % 4096))


_MARK_COUNTS: dict[str, int] = {}


def mark(label: str) -> str:
    """A searchable marker that is unique per test yet identical across runs.

    Marker text feeds the (deterministic) fake embedder, so random markers
    would make rankings differ between runs. Deriving it from the test node
    id keeps every run byte-identical while tests still never share markers.
    """
    node = os.environ.get("PYTEST_CURRENT_TEST", "").rsplit(" (", 1)[0]
    count = _MARK_COUNTS.get(node, 0) + 1
    _MARK_COUNTS[node] = count
    digest = hashlib.sha1(f"{node}|{label}|{count}".encode(), usedforsecurity=False).hexdigest()
    return f"{label}{digest[:8]}"


def wait_until(predicate, *, timeout: float = 20.0, interval: float = 0.05, what: str = "condition"):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(interval)
    raise AssertionError(f"timed out after {timeout}s waiting for {what} (last={last!r})")


async def async_wait_until(predicate, *, timeout: float = 20.0, interval: float = 0.05,
                           what: str = "condition"):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = predicate()
        if asyncio.iscoroutine(last):
            last = await last
        if last:
            return last
        await asyncio.sleep(interval)
    raise AssertionError(f"timed out after {timeout}s waiting for {what} (last={last!r})")


def heartbeat(port: int, timeout: float = 0.5) -> bool:
    try:
        with urllib.request.urlopen(  # nosec B310 - loopback test server
            f"http://127.0.0.1:{port}/api/v2/heartbeat", timeout=timeout
        ) as response:
            return response.status == 200 and "heartbeat" in json.loads(response.read()).__repr__()
    except OSError:
        return False


class ChromaServer:
    """A throwaway ``chroma run`` on an ephemeral loopback port.

    ``.venv/bin/chroma`` has a stale shebang, so the CLI entry point is called
    through the interpreter instead.
    """

    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.port = 0
        self.process: subprocess.Popen | None = None
        self.log_path = self.data_dir.parent / f"{self.data_dir.name}.log"

    def start(self, *, port: int | None = None, timeout: float = 30.0) -> "ChromaServer":
        self.data_dir.mkdir(parents=True, exist_ok=True)
        for _attempt in range(3):
            self.port = port or free_port()
            code = (
                "import sys; from chromadb.cli.cli import app; "
                f"sys.argv=['chroma','run','--path',{str(self.data_dir)!r},"
                f"'--host','127.0.0.1','--port','{self.port}']; app()"
            )
            env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "TMPDIR")}
            env["ANONYMIZED_TELEMETRY"] = "False"
            log = open(self.log_path, "ab")  # noqa: SIM115 - closed in stop()
            self.process = subprocess.Popen(  # noqa: S603 - fixed interpreter + literal code
                [sys.executable, "-c", code], stdout=log, stderr=subprocess.STDOUT, env=env,
                start_new_session=True,
            )
            self._log = log
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if heartbeat(self.port):
                    return self
                if self.process.poll() is not None:
                    break
                time.sleep(0.05)
            self.stop()
            if port:
                break
        raise RuntimeError(f"chroma server did not start; see {self.log_path}")

    def stop(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=10)
        self.process = None
        log = getattr(self, "_log", None)
        if log is not None:
            log.close()
            self._log = None


def mem0_env(*, root: Path, chroma_port: int, collection: str, alpha: bool,
             extra: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for one isolated Mem0 world (in-process or subprocess)."""
    home = root / "home"
    state = root / "state"
    for directory in (home, state, root / "mem0dir"):
        directory.mkdir(parents=True, exist_ok=True)
    home.chmod(0o700)  # oauth_manager refuses group/other-accessible homes
    env = {
        "HOME": str(home),
        "MEM0_DIR": str(root / "mem0dir"),
        "MEM0_TELEMETRY": "False",
        "ANONYMIZED_TELEMETRY": "False",
        "BOT_STATE_DIR": str(state),
        "LLM_MEM0_STATE_DIR": str(state),
        "CHROMA_MODE": "server",
        "CHROMA_HOST": "127.0.0.1",
        "CHROMA_PORT": str(chroma_port),
        "MEM0_COLLECTION_NAME": collection,
        "MEM0_HISTORY_DB_PATH": str(root / "mem0dir" / "history.db"),
        "MEM0_QUERY_EMBED_CACHE_TTL_S": "0",
        "MEM0_HELPER_TIMEOUT_S": "10",
        "OPENAI_API_KEY": "e2e-fake-openai",
        "ANTHROPIC_API_KEY": "e2e-fake-anthropic",
        "PYTHON_DOTENV_DISABLED": "1",
        "OAUTH_NO_REFRESH": "1",
        "OAUTH_PRIMARY_CREDENTIALS_PATH": str(home / "missing-credentials.json"),
        "OAUTH_FAILOVER_CREDENTIALS_PATH": str(home / "missing-failover.json"),
        "LLM_MEM0_DISABLE_KEYCHAIN": "1",
        "LLM_MEM0_ALLOW_TOKEN_REFRESH": "0",
        "MEM0_ALPHA_ENABLED": "1" if alpha else "0",
        "MEM0_INTEGRITY_MODE": "legacy",
    }
    if extra:
        env.update(extra)
    return env


# Variables that must not leak from the developer shell into a lane world.
SCRUBBED_ENV = (
    "OPENROUTER_API_KEY",
    "OPENCODE_API_KEY",
    "BOT_AUX_LLM_PROVIDER",
    "MEM0_LLM_PROVIDER",
    "MEM0_MCP_ALLOWED_USER_IDS",
    "MCP_HTTP_PORT",
    "MEM0_RETRIEVAL_MODE",
    "CODEX_APP_SERVER_ENABLED",
)


def assert_vendored_alpha() -> None:
    """The imported llm_mem0 must be this checkout's vendor snapshot.

    Locally the lane prepends vendor/mem0-alpha to PYTHONPATH; CI installs the
    same tree from requirements.lock. Either way the sources must match.
    """
    import llm_mem0

    installed = Path(llm_mem0.__file__).resolve().parent
    vendored = VENDOR_ALPHA / "llm_mem0"
    if installed == vendored.resolve():
        return
    drift = sorted(
        str(path.relative_to(vendored)) for path in vendored.rglob("*.py")
        if not (installed / path.relative_to(vendored)).is_file()
        or (installed / path.relative_to(vendored)).read_bytes() != path.read_bytes()
    )
    assert not drift, f"llm_mem0 at {installed} differs from vendor/mem0-alpha: {drift[:10]}"


def subprocess_env(world_env: dict[str, str], **extra: str) -> dict[str, str]:
    """Full environment for a lane subprocess (fakes on, vendor alpha first)."""
    env = {k: v for k, v in os.environ.items()
           if k in ("PATH", "LANG", "LC_ALL", "TMPDIR", "TZ")}
    env.update(world_env)
    env["MEM0_E2E_FAKES"] = "1"
    env["PYTHONPATH"] = os.pathsep.join([str(BOOT_DIR), str(VENDOR_ALPHA), str(REPO_ROOT)])
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    env.update(extra)
    return env


def _is_production_path(path: str) -> bool:
    # The kanae-prod virtualenv is the lane interpreter; its site-packages are
    # expected. Source files of either production tree are not.
    return any(path.startswith(p) for p in PRODUCTION_PATHS) and "/.venv/" not in path


def assert_no_production_modules() -> None:
    leaked = sorted(
        name for name, module in list(sys.modules.items())
        if _is_production_path(str(getattr(module, "__file__", "") or ""))
    )
    assert not leaked, f"modules imported from a production tree: {leaked}"
