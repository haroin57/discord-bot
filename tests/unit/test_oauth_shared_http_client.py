"""#145: one pooled httpx client / TLS context for every AsyncAnthropic."""

import ssl
import threading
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


def _ssl_contexts_built_here(monkeypatch) -> list[ssl.SSLContext]:
    """Record every ``ssl.SSLContext`` this thread constructs from now on.

    This used to be a census (``isinstance`` over ``gc.get_objects()``, before
    and after). The census changes what it counts: ``isinstance`` reads
    ``__class__`` on every live object, and on ``openai``'s lazy module-level
    client that builds a real ``OpenAI`` client, whose httpx transport makes a
    TLS context of its own. In a worker where an earlier test had imported
    ``openai``, the first census created that context after taking its
    snapshot and the second one counted it (``assert 4 == 3``).
    """
    built: list[ssl.SSLContext] = []
    real_new = ssl.SSLContext.__new__
    me = threading.get_ident()

    def recording_new(cls, *args, **kwargs):
        ctx = real_new(cls, *args, **kwargs)
        if threading.get_ident() == me:
            built.append(ctx)
        return ctx

    monkeypatch.setattr(ssl.SSLContext, "__new__", staticmethod(recording_new))
    return built


async def test_clients_share_one_transport():
    first = om.make_async_oauth_client(default_headers={})
    second = om.make_async_oauth_client(default_headers={})
    assert first._client is second._client
    await first._client.aclose()


async def test_many_turns_keep_one_tls_context(monkeypatch):
    clients = [om.make_async_oauth_client(default_headers={}) for _ in range(3)]
    shared = om._nodejs_ssl_context
    assert shared is not None
    built = _ssl_contexts_built_here(monkeypatch)
    for _ in range(40):
        clients.append(om.make_async_oauth_client(default_headers={}))
    assert built == []
    assert om._nodejs_ssl_context is shared
    assert len({id(c._client) for c in clients}) == 1
    assert clients[0]._client._transport._pool._ssl_context is shared
    await clients[0]._client.aclose()


async def test_first_client_builds_exactly_one_tls_context(monkeypatch):
    built = _ssl_contexts_built_here(monkeypatch)
    client = om.make_async_oauth_client(default_headers={})
    assert built == [om._nodejs_ssl_context]
    await client._client.aclose()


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
