"""Fixtures for the deterministic Mem0 E2E lane (ADR-0068).

Layering (higher scope first, so each layer is ready before the root
conftest's per-test process-state snapshot is taken):

* ``_network_guard`` (autouse): any connect / DNS lookup outside loopback
  raises, so "no network, no paid API" is enforced, not assumed. Lane
  subprocesses install the same guard from ``_boot/sitecustomize.py``.
* ``chroma_server`` (session, per xdist worker): a real ``chroma run`` on an
  ephemeral port and a tmp dir.
* ``world`` (module, params ``legacy`` / ``alpha``): one Mem0 stack in this
  process -- env pointing at the lane chroma with a fresh collection, fresh
  imports of ``services.mem0`` (+ ``llm_mem0``/``mem0``) and the fakes. Tests
  isolate from each other through fresh snowflakes, never by sharing ids.
* ``discord`` (function): the real ``bot.on_message`` with only Discord and
  the main model call mocked; Mem0 recall/ingest are real.
"""

from __future__ import annotations

import shutil
import socket
import sys
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest

# pytest's prepend import mode puts this directory on sys.path (no
# __init__.py here), so the helper modules next to the tests import directly.
import _mem0e2e_fakes as fakes
import _mem0e2e_support as support

# Module prefixes a world re-imports so MEM0_ALPHA_ENABLED / telemetry / the
# fakes bind fresh. Restored to the pre-world objects on teardown.
_WORLD_PREFIXES = (
    "mem0", "llm_mem0", "bot", "bot_commands", "bot_pipeline", "bot_preprocess",
    "bot_record", "bot_ui", "config", "services", "utils", "mcp_mem0_server",
    "mem0_hook_daemon", "free_code_commands",
)


def _is_world_module(name: str) -> bool:
    return any(name == p or name.startswith(p + ".") for p in _WORLD_PREFIXES)


@pytest.fixture(autouse=True)
def _network_guard(request):
    if request.node.get_closest_marker("mem0_live") is not None:
        yield  # the opt-in live lane talks to the real providers
        return
    original_connect = socket.socket.connect
    original_getaddrinfo = socket.getaddrinfo
    socket.socket.connect = fakes.guarded_connect(original_connect)
    socket.getaddrinfo = fakes.guarded_getaddrinfo(original_getaddrinfo)
    try:
        yield
    finally:
        socket.socket.connect = original_connect
        socket.getaddrinfo = original_getaddrinfo


@pytest.fixture(scope="session")
def lane_tmp():
    # Short absolute paths: unix socket paths are limited to 108 bytes.
    root = Path(tempfile.mkdtemp(prefix="m0e2e-"))
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


@pytest.fixture(scope="session")
def chroma_server(lane_tmp):
    server = support.ChromaServer(lane_tmp / "chroma").start()
    try:
        yield server
    finally:
        server.stop()


@dataclass
class World:
    path: str                      # "legacy" | "alpha"
    root: Path
    env: dict[str, str]
    chroma: support.ChromaServer
    script: fakes.Script
    mem0: object = None            # services.mem0 package
    extra: dict = field(default_factory=dict)

    @property
    def alpha(self) -> bool:
        return self.path == "alpha"

    def client_modules(self) -> set:
        modules = {sys.modules["services.mem0.client"]}
        original = getattr(self.mem0, "_client_orig", None)
        if original is not None:
            modules.add(original)
        return modules

    async def rows(self, user_id: str) -> list[dict]:
        return await self.mem0.get_all_memories(str(user_id), limit=None) or []

    async def texts(self, user_id: str) -> list[str]:
        return [str(r.get("memory", "")) for r in await self.rows(user_id)]

    async def add(self, user_id: str, text: str, assistant: str = "了解です") -> dict:
        return await self.mem0.add_memories(
            [{"role": "user", "content": text}, {"role": "assistant", "content": assistant}],
            user_id=str(user_id),
        )


def build_world(path: str, chroma: support.ChromaServer, root: Path,
                extra_env: dict[str, str] | None = None, *, fakes_on: bool = True):
    """Build one world; returns ``(world, teardown)``.

    ``fakes_on=False`` is only for the opt-in live lane (real providers).
    """
    saved = {n: m for n, m in sys.modules.items() if _is_world_module(n)}
    mp = pytest.MonkeyPatch()
    env = support.mem0_env(
        root=root, chroma_port=chroma.port,
        collection=f"e2e_{path}_{uuid.uuid4().hex[:10]}", alpha=(path == "alpha"),
        extra=extra_env,
    )
    for name in support.SCRUBBED_ENV:
        mp.delenv(name, raising=False)
    for key, value in env.items():
        mp.setenv(key, value)
    for name in list(sys.modules):
        if _is_world_module(name):
            del sys.modules[name]
    mp.syspath_prepend(str(support.VENDOR_ALPHA))
    world = World(path=path, root=root, env=env, chroma=chroma, script=fakes.Script())

    def teardown():
        for name in list(sys.modules):
            if _is_world_module(name):
                del sys.modules[name]
        sys.modules.update(saved)
        mp.undo()

    try:
        if fakes_on:
            fakes.install_fake_embedder()
        import services.mem0 as mem0_pkg  # noqa: PLC0415
        import services.mem0.client  # noqa: F401,PLC0415

        world.mem0 = mem0_pkg
        if fakes_on:
            fakes.install_fake_llm(world.client_modules(), world.script)
        if path == "alpha":
            support.assert_vendored_alpha()
        assert mem0_pkg._alpha_enabled() is (path == "alpha")
    except BaseException:
        teardown()
        raise
    return world, teardown


@pytest.fixture(scope="module", params=["legacy", "alpha"])
def world(request, chroma_server, lane_tmp):
    root = lane_tmp / f"world-{uuid.uuid4().hex[:8]}"
    built, teardown = build_world(request.param, chroma_server, root)
    try:
        yield built
    finally:
        teardown()
        shutil.rmtree(root, ignore_errors=True)


@pytest.fixture
def script(world):
    world.script.clear()
    yield world.script
    world.script.clear()


@pytest.fixture
def ids():
    """Fresh per-test identities: two admins (haroin / b0nchichi roles), one
    non-admin, one unknown user, and two channels."""
    return SimpleNamespace(
        haroin=int(support.snowflake()), b0n=int(support.snowflake()),
        outsider=int(support.snowflake()), unknown=int(support.snowflake()),
        channel=int(support.snowflake()), channel2=int(support.snowflake()),
    )


# ---------------------------------------------------------------------------
# Discord pipeline
# ---------------------------------------------------------------------------

class Discord:
    """Drive the real ``bot.on_message`` and wait for Mem0 side effects."""

    def __init__(self, bot, harness, capture, ids, world):
        self.bot = bot
        self.h = harness
        self.capture = capture
        self.ids = ids
        self.world = world
        self.names = {ids.haroin: "佐々木暖人", ids.b0n: "b0nchichi",
                      ids.outsider: "Outsider", ids.unknown: "Unknown"}

    @staticmethod
    def message_id() -> int:
        return int(support.snowflake())

    async def send(self, author_id: int, content: str, *, channel_id: int | None = None,
                   settle: bool = True, **kwargs):
        channel = kwargs.pop("channel", None) or self.h.make_channel(
            channel_id=channel_id or self.ids.channel,
            is_dm=kwargs.pop("is_dm", False), is_thread=kwargs.pop("is_thread", False),
        )
        result = await self.h.drive(
            self.capture, author_id=author_id, content=content, channel=channel,
            message_id=self.message_id(), settle=False,
            display_name=kwargs.pop("display_name", self.names.get(author_id, "Someone")), **kwargs,
        )
        if settle:
            await self.settle()
        return result

    async def settle(self, timeout: float = 30.0) -> None:
        """Wait until every bot background task (outbox, batch ingest) is done."""
        tasks = self.bot._background_tasks

        def idle():
            return all(t.done() for t in list(tasks))

        await support.async_wait_until(idle, timeout=timeout, what="bot background tasks")


@pytest.fixture
def discord(world, ids, monkeypatch):
    from tests import _e2e_harness as harness  # noqa: PLC0415

    bot = harness.ensure_bot_module()
    support.assert_no_production_modules()
    admins = {ids.haroin, ids.b0n}
    bot._channel_semas.clear()
    monkeypatch.setattr("bot.ADMIN_USER_IDS", admins)
    monkeypatch.setattr("bot.BOT_KEYWORDS", [harness.WAKE_KEYWORD])
    monkeypatch.setattr("bot.BOT_ROLE_IDS", set())
    monkeypatch.setattr("bot.COOLDOWN_SECONDS", 0)
    monkeypatch.setattr("bot.RESTRICTED_COOLDOWN_SECONDS", 0)
    monkeypatch.setattr("bot.RESTRICTED_DAILY_QUOTA", 1000)
    monkeypatch.setattr("bot.MAX_COOLDOWN_ENTRIES", 1000)
    from services import rate_limit  # noqa: PLC0415

    rate_limit.reset_for_tests()
    for name, value in (("COOLDOWN_SECONDS", 0), ("RESTRICTED_COOLDOWN_SECONDS", 0),
                        ("RESTRICTED_DAILY_QUOTA", 1000), ("MAX_COOLDOWN_ENTRIES", 1000)):
        monkeypatch.setattr(rate_limit, name, value)
    capture = harness.CallCapture()
    monkeypatch.setattr("bot.call_with_tools", capture)
    monkeypatch.setattr("bot.get_http_session", AsyncMock(return_value=MagicMock()))
    monkeypatch.setattr("bot.cleanup_attachments", lambda paths: None)
    bot_user = MagicMock()
    bot_user.id = harness.BOT_USER_ID
    with patch.object(type(bot.bot), "user", new_callable=PropertyMock, return_value=bot_user):
        driver = Discord(bot, harness, capture, ids, world)
        yield driver
