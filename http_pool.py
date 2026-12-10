"""
http_pool.py

One shared, keep-alive httpx.AsyncClient per running event loop.

Opening a fresh AsyncClient for every Gemini / Pinecone call costs a new TCP + TLS
handshake each time (measured ~1.5-2.5 s per call from India vs ~0.35-0.45 s on a warm
connection). Every outbound call in the request path should go through `pooled_client`.

Usage (drop-in for `async with httpx.AsyncClient(timeout=X) as client:`):

    async with pooled_client(timeout=12.0) as client:
        resp = await client.post(url, json=payload)
        async with client.stream("POST", url, json=payload) as resp: ...

The shared client is never closed by `pooled_client`; per-call timeouts are applied to each request.
"""
import asyncio
import weakref
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Optional

import httpx

_LIMITS = httpx.Limits(max_connections=200, max_keepalive_connections=50, keepalive_expiry=120.0)
_DEFAULT_TIMEOUT = httpx.Timeout(60.0, connect=10.0)

_clients: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient]" = weakref.WeakKeyDictionary()


def get_shared_client() -> httpx.AsyncClient:
    loop = asyncio.get_running_loop()
    client = _clients.get(loop)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(timeout=_DEFAULT_TIMEOUT, limits=_LIMITS)
        _clients[loop] = client
    return client


class _TimeoutBoundClient:
    """Thin view over the shared client that applies a per-call timeout to every request."""

    def __init__(self, client: httpx.AsyncClient, timeout: Any):
        self._client = client
        self._timeout = timeout

    def _kw(self, kwargs: dict) -> dict:
        if self._timeout is not None:
            kwargs.setdefault("timeout", self._timeout)
        return kwargs

    async def post(self, url: str, **kwargs: Any) -> httpx.Response:
        return await self._client.post(url, **self._kw(kwargs))

    async def get(self, url: str, **kwargs: Any) -> httpx.Response:
        return await self._client.get(url, **self._kw(kwargs))

    def stream(self, method: str, url: str, **kwargs: Any):
        return self._client.stream(method, url, **self._kw(kwargs))


@asynccontextmanager
async def pooled_client(timeout: Optional[Any] = None) -> AsyncIterator[_TimeoutBoundClient]:
    yield _TimeoutBoundClient(get_shared_client(), timeout)


async def close_shared_clients() -> None:
    for client in list(_clients.values()):
        try:
            await client.aclose()
        except Exception:
            pass
    _clients.clear()
