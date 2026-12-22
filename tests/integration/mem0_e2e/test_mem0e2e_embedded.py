"""A. The same Mem0 stack with ``CHROMA_MODE=embedded`` (no chroma server).

Embedded mode is the recovery deployment the bot supports (a persistent
in-process Chroma under ``STATE_DIR/mem0_db``). It is the cheap in-process
counterpart of the server lane: no subprocess, same fakes, same namespace and
delete contract. (An ``EphemeralClient`` is not a configuration the bot can
run, so the lane does not invent one.)
"""

from __future__ import annotations

import shutil
import uuid
from pathlib import Path

import pytest

import _mem0e2e_support as support
from conftest import build_world

pytestmark = [pytest.mark.mem0_e2e]


@pytest.fixture(scope="module", params=["legacy", "alpha"])
def world(request, chroma_server, lane_tmp):
    root = lane_tmp / f"embedded-{uuid.uuid4().hex[:8]}"
    built, teardown = build_world(request.param, chroma_server, root,
                                  extra_env={"CHROMA_MODE": "embedded", "CHROMA_PORT": "9"})
    try:
        yield built
    finally:
        teardown()
        shutil.rmtree(root, ignore_errors=True)


async def test_embedded_round_trip_namespaces_and_delete(world, script):
    owner, other = support.snowflake(), support.snowflake()
    value, foreign = f"EMB{uuid.uuid4().hex[:8]}", f"FOR{uuid.uuid4().hex[:8]}"
    await world.add(owner, f"先輩は {value} という本を読んでいます。")
    await world.add(other, f"別の人は {foreign} という本を読んでいます。")
    found = await world.mem0.search_memories(f"{value} という本を読んでいます", owner, limit=5)
    assert [m for m in found if value in m["memory"]]
    assert not [m for m in found if foreign in m["memory"]]
    target = next(r for r in await world.rows(owner) if value in r["memory"])
    assert await world.mem0.delete_memory(target["id"]) is True
    assert not any(value in t for t in await world.texts(owner))
    assert any(foreign in t for t in await world.texts(other))


def test_embedded_store_lives_under_the_state_dir(world):
    from config import STATE_DIR

    mem = world.mem0.client._get_mem0()
    assert mem is not None
    assert (Path(STATE_DIR) / "mem0_db").is_dir()
    assert not support.heartbeat(9), "embedded mode must not depend on a server"
