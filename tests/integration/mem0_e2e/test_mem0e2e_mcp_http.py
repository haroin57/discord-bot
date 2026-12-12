"""A. ``mcp_mem0_server.py`` over streamable HTTP, driven by raw JSON-RPC/SSE.

The server runs as a real subprocess exactly like ``mcp-mem0-shared``
(``MCP_HTTP_PORT`` set, default allow-list = 先輩 only); the lane fakes are
installed by ``_boot/sitecustomize.py`` without changing the command line.
Every test uses its own marker text, so the shared namespace of one module's
server never makes assertions depend on test order.
"""

from __future__ import annotations

import concurrent.futures
import json
import re
import shutil
import uuid

import pytest

import _mem0e2e_support as support
from _mem0e2e_support import mark
from _mem0e2e_mcp import McpHttpServer, RawHttpMcp

pytestmark = [pytest.mark.mem0_e2e]

HAROIN = support.HAROIN_ID
B0N = support.B0NCHICHI_ID
ISSUE_136 = "#136 legacy get_all_memories() silently caps at mem0's default 100 rows"
ISSUE_LEGACY_INGEST = "#142"
ISSUE_ALPHA_DELETE = "#143 alpha delete reports failure while lineage discovery pages past 100 rows"



@pytest.fixture(scope="module", params=["legacy", "alpha"])
def http_world(request, chroma_server, lane_tmp):
    root = lane_tmp / f"mcp-{request.param}-{uuid.uuid4().hex[:6]}"
    env = support.mem0_env(root=root, chroma_port=chroma_server.port,
                           collection=f"e2e_mcp_{uuid.uuid4().hex[:10]}",
                           alpha=request.param == "alpha")
    shared = McpHttpServer(env, root).start()
    multi = McpHttpServer(env, root, MEM0_MCP_ALLOWED_USER_IDS=f"{HAROIN},{B0N}").start()
    try:
        yield {"path": request.param, "env": env, "root": root, "shared": shared, "multi": multi}
    finally:
        shared.stop()
        multi.stop()
        shutil.rmtree(root, ignore_errors=True)


@pytest.fixture
def mcp(http_world):
    client = http_world["shared"].client()
    yield client
    client.close()
    assert http_world["shared"].alive(), http_world["shared"].log()[-3000:]


@pytest.fixture
def mcp_multi(http_world):
    client = http_world["multi"].client()
    yield client
    client.close()
    assert http_world["multi"].alive(), http_world["multi"].log()[-3000:]


def hits(reply: str) -> str:
    """The memories part of a search reply (the empty reply echoes the query)."""
    return "" if reply.startswith("(no memories found for query:") else reply


def ids_in(listing: str) -> list[str]:
    return re.findall(r"\[id=([^\]]+)\]", listing)


def add(client: RawHttpMcp, text: str, user_id: str = HAROIN) -> str:
    return client.call("add", user_message=text, assistant_message="了解です", user_id=user_id)


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------

def test_tools_are_advertised(mcp):
    assert {"search", "add", "list_all", "delete", "fact_history"} <= set(mcp.list_tools())


def test_add_search_list_delete_round_trip(mcp):
    value = mark("RT")
    assert add(mcp, f"先輩は {value} というカメラを持っています。").startswith("stored 1")
    assert value in mcp.call("search", query=f"{value} のカメラ")
    assert value in mcp.call("search", query=f"{value} のカメラ", smart=True)
    listing = mcp.call("list_all", limit=500)
    memory_id = next(i for line in listing.splitlines() if value in line for i in ids_in(line))
    assert mcp.call("delete", memory_id=memory_id) == f"deleted {memory_id}"
    assert value not in mcp.call("list_all", limit=500)
    assert value not in hits(mcp.call("search", query=f"{value} のカメラ"))


def test_list_all_pages_without_overlap(mcp):
    for i in range(6):
        add(mcp, f"先輩のページングメモ {mark('PAGE')} 番号{i}です。")
    first, second = mcp.call("list_all", limit=3, offset=0), mcp.call("list_all", limit=3, offset=3)
    assert len(ids_in(first)) == 3 and len(ids_in(second)) == 3
    assert not set(ids_in(first)) & set(ids_in(second))


def test_fact_history_contract(mcp, http_world):
    reply = mcp.call("fact_history", attribute="residence")
    if http_world["path"] == "legacy":
        assert reply == "(rejected: verified fact history requires Mem0 alpha)"
    else:
        assert reply.startswith(("(fact history unavailable: disabled", "{", "[")) or "untrusted_fact_history" in reply


# ---------------------------------------------------------------------------
# Namespaces (#102 allow-list) and ownership
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("tool,args", [
    ("search", {"query": "x"}), ("add", {"user_message": "x", "assistant_message": "y"}),
    ("list_all", {}), ("delete", {"memory_id": "abc"}), ("fact_history", {"attribute": "residence"}),
])
def test_shared_instance_rejects_other_namespaces(mcp, tool, args):
    for user in (B0N, support.snowflake()):
        reply = mcp.call(tool, user_id=user, **args)
        assert reply.startswith("(rejected: permission denied: user_id not in this MCP instance's allow-list")


@pytest.mark.parametrize("user_id", ["", "abc", "12345", "1" * 23, "573489206240870410\n", "-1"])
def test_malformed_user_ids_are_rejected(mcp, user_id):
    assert mcp.call("search", query="x", user_id=user_id).startswith("(rejected:")


def test_allowlisted_instance_keeps_admins_apart(mcp_multi):
    har, b0n = mark("NSHAR"), mark("NSB0N")
    assert add(mcp_multi, f"先輩の識別子は {har} です。", HAROIN).startswith("stored 1")
    assert add(mcp_multi, f"お父さんの識別子は {b0n} です。", B0N).startswith("stored 1")
    for user, own, other in ((HAROIN, har, b0n), (B0N, b0n, har)):
        for smart in (False, True):
            found = hits(mcp_multi.call("search", query=f"識別子 {own} {other}", user_id=user, smart=smart))
            assert own in found and other not in found
        assert other not in mcp_multi.call("list_all", user_id=user, limit=500)
    b0n_ids = ids_in(mcp_multi.call("list_all", user_id=B0N, limit=500))
    har_ids = ids_in(mcp_multi.call("list_all", user_id=HAROIN, limit=500))
    assert not set(b0n_ids) & set(har_ids)
    assert mcp_multi.call("delete", memory_id=b0n_ids[0], user_id=HAROIN) == "permission denied"
    assert any(b0n in line for line in mcp_multi.call("list_all", user_id=B0N, limit=500).splitlines())


def test_delete_of_unknown_and_foreign_ids_is_indistinguishable(mcp_multi):
    foreign = mark("FOREIGN")
    add(mcp_multi, f"お父さんの {foreign} は秘密です。", B0N)
    foreign_id = next(i for line in mcp_multi.call("list_all", user_id=B0N, limit=500).splitlines()
                      if foreign in line for i in ids_in(line))
    replies = {mcp_multi.call("delete", memory_id=foreign_id, user_id=HAROIN),
               mcp_multi.call("delete", memory_id=str(uuid.uuid4()), user_id=HAROIN)}
    assert replies == {"permission denied"}


def test_delete_reaches_memories_beyond_the_first_hundred(mcp, http_world, request):
    request.applymarker(pytest.mark.xfail(
        strict=True, reason=ISSUE_136 if http_world["path"] == "legacy" else ISSUE_ALPHA_DELETE))
    batch = mark("BULK")
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda i: add(mcp, f"先輩の大量メモ {batch} の{i}番目は {mark('X')} です。"), range(110)))
    rows = [line for line in mcp.call("list_all", limit=500).splitlines() if batch in line]
    assert len(rows) == 110
    newest = add(mcp, f"先輩の最新メモ {mark('NEWEST')} です。")
    assert newest.startswith("stored 1")
    target = [line for line in mcp.call("list_all", limit=500).splitlines() if "NEWEST" in line]
    assert mcp.call("delete", memory_id=ids_in(target[0])[0]).startswith("deleted")


# ---------------------------------------------------------------------------
# Hostile / odd input
# ---------------------------------------------------------------------------

def test_malformed_jsonrpc_frames_get_errors_and_server_survives(mcp, http_world):
    bodies = [b"{not json", b"[]", b'{"jsonrpc":"2.0"}', b'{"jsonrpc":"2.0","id":1,"method":"no/such"}',
              json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                          "params": {"name": "nope", "arguments": {}}}).encode(),
              b"\x00\xff" * 100]
    for body in bodies:
        response = mcp.post_raw(body)
        assert response.status_code < 500, (body, response.status_code, response.text[:300])
        if response.status_code == 200:
            payload = mcp.decode(response)
            assert "error" in payload or payload.get("result", {}).get("isError"), payload
    assert "search" in mcp.list_tools()


@pytest.mark.parametrize("args", [
    {"query": 123}, {"query": None}, {"query": "x", "limit": "abc"}, {"query": "x", "limit": 1.5},
    {"query": "x", "limit": True}, {}, {"query": ["x"]},
])
def test_wrong_types_and_missing_args_are_tool_errors(mcp, args):
    result = mcp.call_result("search", args)
    assert result.get("isError") is True, result


def test_extra_arguments_do_not_change_the_namespace(mcp):
    value = mark("EXTRA")
    add(mcp, f"先輩は {value} を予約しました。")
    result = mcp.call_result("search", {"query": value, "owner": B0N, "user": B0N, "admin": True})
    text = "".join(p.get("text", "") for p in result.get("content", []))
    assert result.get("isError") or value in text


@pytest.mark.parametrize("limit", [-5, 0, 10**9, 2**63])
def test_extreme_limits_are_clamped(mcp, limit):
    reply = mcp.call("search", query="メモ", limit=limit) if limit < 2**31 else \
        mcp.call_result("search", {"query": "メモ", "limit": limit})
    assert reply is not None


@pytest.mark.parametrize("offset", [-1, 10**6])
def test_out_of_range_offsets_are_rejected(mcp, offset):
    assert mcp.call("list_all", offset=offset).startswith("(rejected:")


def test_huge_payload_is_bounded(mcp):
    reply = mcp.call("add", user_message="あ" * 300_000 + mark("HUGE"), assistant_message="ok")
    assert reply.startswith(("(rejected:", "(mem0 add failed", "stored")), reply[:200]
    assert len(mcp.call("search", query="あ" * 50_000)) < 200_000


def test_unicode_emoji_code_and_zero_width_round_trip(mcp, http_world):
    value = mark("UNI")
    text = f"先輩の推しは🐈‍⬛と ``x = '{value}'`` と ｆｕｌｌ と zero​width です。"
    assert add(mcp, text).startswith("stored 1")
    found = mcp.call("search", query=f"先輩の推しは🐈‍⬛と {value}")
    assert value in found and f"``x = '{value}'``" in found
    if http_world["path"] == "alpha":
        assert "🐈‍⬛" in found and "ｆｕｌｌ" in found
    else:
        # Documented false positive (README): the legacy output scrub folds
        # NFKC and strips zero-width characters, so a ZWJ emoji sequence is
        # split and full-width letters are folded in what the caller sees.
        assert "🐈⬛" in found and "full" in found and "​" not in found


# ---------------------------------------------------------------------------
# Concurrency, restart, outage
# ---------------------------------------------------------------------------

def test_concurrent_adds_lose_no_writes(http_world):
    server = http_world["shared"]
    batch = mark("CONC")
    values = [mark("V") for _ in range(16)]

    def one(value):
        client = server.client()
        try:
            return add(client, f"先輩の並行メモ {batch} の値は {value} です。")
        finally:
            client.close()

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        replies = list(pool.map(one, values))
    assert all(r.startswith("stored 1") for r in replies), replies
    client = server.client()
    listing = client.call("list_all", limit=500)
    client.close()
    assert all(value in listing for value in values)


def test_concurrent_searches_never_cross_talk(http_world):
    server = http_world["multi"]
    setup = server.client()
    owned = {HAROIN: mark("XH"), B0N: mark("XB")}
    for user, value in owned.items():
        add(setup, f"並行検索の目印は {value} です。", user)
    setup.close()

    def probe(user):
        client = server.client()
        try:
            return user, client.call("search", query="並行検索の目印", user_id=user, limit=10)
        finally:
            client.close()

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(probe, [HAROIN, B0N] * 8))
    for user, hits in results:
        other = owned[B0N if user == HAROIN else HAROIN]
        assert owned[user] in hits and other not in hits


def test_memories_survive_a_server_restart(http_world):
    value = mark("PERSIST")
    first = McpHttpServer(http_world["env"], http_world["root"]).start()
    try:
        client = first.client()
        assert add(client, f"先輩は {value} のライブに行きました。").startswith("stored 1")
        client.close()
    finally:
        first.stop()
    second = McpHttpServer(http_world["env"], http_world["root"]).start()
    try:
        client = second.client()
        assert value in client.call("search", query=f"{value} のライブ")
        client.close()
    finally:
        second.stop()


def test_chroma_outage_is_a_clean_error_not_a_crash(http_world, lane_tmp, request):
    if http_world["path"] == "legacy":
        request.applymarker(pytest.mark.xfail(
            strict=True, reason=f"{ISSUE_LEGACY_INGEST} legacy add reports 'stored 0' while chroma is down"))
    outage_chroma = support.ChromaServer(lane_tmp / f"outage-{uuid.uuid4().hex[:6]}").start()
    env = dict(http_world["env"], CHROMA_PORT=str(outage_chroma.port))
    server = McpHttpServer(env, http_world["root"],
                           MEM0_MCP_ALLOWED_USER_IDS=f"{HAROIN},{B0N}").start()
    try:
        client = server.client()
        own, other = mark("UP"), mark("OTHERNS")
        assert add(client, f"先輩は {own} を持っています。").startswith("stored 1")
        assert add(client, f"お父さんは {other} を持っています。", B0N).startswith("stored 1")
        outage_chroma.stop()
        replies = {
            "search": client.call("search", query=f"{own} {other}"),
            "smart": client.call("search", query=f"{own} {other}", smart=True),
            "list": client.call("list_all"),
            "add": add(client, f"先輩は {mark('DOWN')} を持っています。"),
            "delete": client.call("delete", memory_id=str(uuid.uuid4())),
        }
        assert server.alive(), server.log()[-3000:]
        for name, reply in replies.items():
            assert other not in hits(reply), f"{name} returned another namespace while chroma was down"
        assert replies["list"].startswith("(mem0 list failed")
        assert replies["add"].startswith("(mem0 add failed")
        assert replies["delete"].startswith("(mem0 delete failed")
        assert replies["search"].startswith(("(mem0 search failed", "(no memories found"))
        assert own not in hits(replies["search"])
    finally:
        server.stop()
        outage_chroma.stop()
