"""Exercise the production model transport with simulated DNS, sockets and TLS."""

import asyncio
import socket
import ssl
from unittest.mock import AsyncMock

import httpcore
import httpx
import pytest
from model_helpers import model_config

from app.errors import GatewayError
from app.model_network import ModelTransport
from app.transport import HTTPTransport

PUBLIC = "93.184.216.34"
LOCAL = "http://127.0.0.1:1234/v1"


@pytest.fixture
async def network(monkeypatch):
    dns, connect = AsyncMock(), AsyncMock()
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", dns)
    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", connect)
    return dns, connect


def records(*addresses):
    return [(None, None, None, "", (address, 443)) for address in addresses]


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "192.168.1.1",
        "100.64.0.1",
        "169.254.169.254",
        "168.63.129.16",
        "224.0.0.1",
        "::1",
        "::ffff:127.0.0.1",
        "fe80::1",
        "fd00::1",
        "64:ff9b::a00:1",
    ],
)
async def test_mixed_dns_is_rejected_before_connect(network, address):
    dns, connect = network
    dns.return_value = records(PUBLIC, address)
    async with httpx.AsyncClient(transport=ModelTransport()) as client:
        with pytest.raises(GatewayError) as error:
            await client.get("https://example.test/v1/models")
        assert error.value.detail.code == "model_destination_blocked"
    connect.assert_not_awaited()


@pytest.mark.parametrize(
    "url,headers",
    [
        ("http://example.test/v1/models", {}),
        ("http://localhost:1234/v1/models", {}),
        ("https://[::1]:1234/v1/models", {}),
        ("http://127.0.0.1:4321/v1/models", {}),
        ("http://127.0.0.1:1234/other/models", {}),
        (LOCAL + "/models", {"Authorization": "Bearer synthetic"}),
        (LOCAL + "/messages", {"X-Api-Key": "synthetic"}),
    ],
)
async def test_restricted_destinations_never_resolve_or_connect(network, url, headers):
    dns, connect = network
    async with httpx.AsyncClient(transport=ModelTransport([LOCAL])) as client:
        with pytest.raises(GatewayError, match="public HTTPS"):
            await client.get(url, headers=headers)
    dns.assert_not_awaited()
    connect.assert_not_awaited()


async def test_dns_failure_is_sanitized(network):
    dns, connect = network
    dns.side_effect = socket.gaierror("synthetic-private-diagnostic")
    async with httpx.AsyncClient(transport=ModelTransport()) as client:
        with pytest.raises(GatewayError) as error:
            await HTTPTransport(client).post(model_config(), "/messages", {})
    assert error.value.detail.code == "upstream_unavailable"
    assert "synthetic-private" not in str(error.value)
    connect.assert_not_awaited()


class Stream(httpcore.AsyncNetworkStream):
    def __init__(self):
        self.data = bytearray()
        self.tls = None

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        assert ssl_context.verify_mode == ssl.CERT_REQUIRED and ssl_context.check_hostname
        self.tls = server_hostname
        return self

    async def write(self, buffer, timeout=None):
        self.data.extend(buffer)

    async def read(self, max_bytes, timeout=None):
        return b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nSet-Cookie: id=hidden\r\n\r\n{}"

    async def aclose(self):
        pass


@pytest.mark.parametrize("local", [True, False])
async def test_connects_to_validated_ip_with_original_host_and_no_cookies(network, local):
    dns, connect = network
    dns.side_effect = [records(PUBLIC, "2606:4700:4700::1111"), records("127.0.0.1")]
    stream = connect.return_value = Stream()
    async with httpx.AsyncClient(transport=ModelTransport([LOCAL])) as client:
        base = LOCAL if local else "https://example.test/v1"
        response = await client.get(base + "/models?limit=2", headers={"cookie": "id=other"})
        assert response.json() == {} and not client.cookies
        assert b"cookie:" not in stream.data.lower()
        if local:
            dns.assert_not_awaited()
            assert connect.await_args.args[:2] == ("127.0.0.1", 1234)
            assert stream.tls is None
        else:
            dns.assert_awaited_once_with("example.test", 443, type=socket.SOCK_STREAM)
            assert connect.await_args.args[:2] == (PUBLIC, 443)
            assert stream.tls == "example.test"
            assert b"Host: example.test" in stream.data


async def test_post_never_follows_provider_redirects():
    requests = []

    def provider(request):
        requests.append(request)
        return httpx.Response(307, headers={"location": "https://other.test/v1"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(provider), follow_redirects=True
    ) as client:
        with pytest.raises(GatewayError, match="rejected"):
            await HTTPTransport(client).post(model_config(), "/messages", {})
    assert len(requests) == 1


async def test_prod_model_test_and_discovery_block_private_dns_without_side_effects(
    tmp_path, network
):
    from app.config import Settings
    from app.main import create_app

    dns, connect = network
    dns.return_value = records("10.0.0.1")
    app = create_app(
        settings=Settings(
            database_path=tmp_path / "network.sqlite3", workspace_root=tmp_path / "workspaces"
        ),
        models=[],
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            payload = {"base_url": "https://example.test/v1", "api_key": "synthetic-only"}
            for path, fields in [
                ("/api/model-discovery", {}),
                ("/api/model-configs/test", {"model": "test", "protocol": "openai_chat"}),
            ]:
                response = await client.post(path, json=payload | fields)
                assert response.status_code == 422
                assert "synthetic-only" not in response.text
                assert response.json()["error"]["code"] == "model_destination_blocked"
                assert response.json()["request_id"] == response.headers["x-request-id"]
            assert not app.state.model_discovery.previews
            assert await app.state.repository.model_configurations() == []
            connect.assert_not_awaited()
