"""Model traffic only. Resolve at socket creation, keeping the original TLS and pool origin."""

import asyncio
import ipaddress
import socket

import httpcore
import httpx

from app.errors import GatewayError

_LOOPBACK = {"localhost": "127.0.0.1", "127.0.0.1": "127.0.0.1", "::1": "::1"}
_ENDPOINTS = ("/models", "/messages", "/responses", "/chat/completions")
_GLOBAL_V6 = ipaddress.IPv6Network("2000::/3")


def blocked() -> GatewayError:
    return GatewayError(
        "model_destination_blocked",
        "Use a public HTTPS model endpoint or a configured local model URL.",
        422,
    )


def _public(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_link_local:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        return ip in _GLOBAL_V6 and not (ip.scope_id or ip.sixtofour or ip.teredo)
    return address != "168.63.129.16"  # Azure platform virtual address.


class _ModelBackend(httpcore.AnyIOBackend):
    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        try:
            async with asyncio.timeout(timeout):
                if host in _LOOPBACK:
                    # Only ModelTransport's exact, operator-configured routes can reach here.
                    addresses = [_LOOPBACK[host]]
                else:
                    records = await asyncio.get_running_loop().getaddrinfo(
                        host, port, type=socket.SOCK_STREAM
                    )
                    addresses = list(dict.fromkeys(record[4][0] for record in records))
                    if not addresses or not all(map(_public, addresses)):
                        raise blocked()
                for address in addresses:
                    try:
                        return await super().connect_tcp(
                            address, port, timeout, local_address, socket_options
                        )
                    except httpcore.ConnectError:
                        if address == addresses[-1]:
                            raise
        except TimeoutError:
            raise httpcore.ConnectTimeout() from None
        except (OSError, ValueError):
            raise httpcore.ConnectError() from None


class ModelTransport(httpx.AsyncHTTPTransport):
    def __init__(self, local_urls=()):
        # HTTPX 0.28 delegates connection management to this pool. Change the
        # socket backend only, so HTTP Host, certificate checks and SNI stay intact.
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(trust_env=False),
            network_backend=_ModelBackend(),
            max_connections=100,
            max_keepalive_connections=20,
            keepalive_expiry=5,
        )
        self._local = {
            httpx.URL(base.rstrip("/") + suffix)
            for base in local_urls
            if httpx.URL(base).host in _LOOPBACK
            for suffix in _ENDPOINTS
        }

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if url.host in _LOOPBACK:
            if url.copy_with(query=None) not in self._local:
                raise blocked()
            if url.scheme == "http" and (
                "authorization" in request.headers or "x-api-key" in request.headers
            ):
                raise blocked()
        elif url.scheme != "https":
            raise blocked()
        # A shared model client must never relay provider cookies across aliases.
        request.headers.pop("cookie", None)
        response = await super().handle_async_request(request)
        response.headers.pop("set-cookie", None)
        return response
