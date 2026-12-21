"""#145: one pooled httpx client / TLS context for every AsyncAnthropic."""

import gc
import ssl
from types import SimpleNamespace

import pytest

from services import oauth_manager as om


@pytest.fixture(autouse=True)
def fresh_cache(monkeypatch):
    monkeypatch.setattr(om, "_shared_http_client", None)
    monkeypatch.setattr(om, "_nodejs_ssl_context", None)
    monkeypatch.setattr(
        om, "_acct", lambda: SimpleNamespace(access_token="tok", name="primary")
    )


def _live_ssl_contexts() -> int:
    gc.collect()
    return sum(1 for obj in gc.get_objects() if isinstance(obj, ssl.SSLContext))


async def test_clients_share_one_transport():
    first = om.make_async_oauth_client(default_headers={})
    second = om.make_async_oauth_client(default_headers={})
    assert first._client is second._client
    await first._client.aclose()


async def test_many_turns_keep_one_tls_context():
    clients = [om.make_async_oauth_client(default_headers={}) for _ in range(3)]
    baseline = _live_ssl_contexts()
    for _ in range(40):
        clients.append(om.make_async_oauth_client(default_headers={}))
    assert _live_ssl_contexts() == baseline
    assert len({id(c._client) for c in clients}) == 1
    await clients[0]._client.aclose()


async def test_closed_client_is_replaced_and_tls_context_reused():
    first = om._get_shared_http_client()
    await first.aclose()
    second = om._get_shared_http_client()
    assert second is not first
    assert not second.is_closed
    assert om._nodejs_ssl_context is not None
    assert second._transport._pool._ssl_context is om._nodejs_ssl_context
    await second.aclose()


def test_no_running_loop_gets_an_uncached_client():
    client = om._get_shared_http_client()
    assert om._shared_http_client is None
    assert client is not om._get_shared_http_client()


async def test_explicit_http_client_is_respected():
    import httpx

    mine = httpx.AsyncClient()
    api = om.make_async_oauth_client(default_headers={}, http_client=mine)
    assert api._client is mine
    assert om._shared_http_client is None
    await mine.aclose()
