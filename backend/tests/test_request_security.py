"""Host/Origin combinations cannot redirect stored credentials or reach local data."""

import httpx
import pytest
from test_model_settings import body, client_for, data

from app.config import Settings
from app.main import create_app


async def test_forged_authority_cannot_change_destination_or_send_credentials(tmp_path):
    requests = []
    async with client_for(tmp_path, handler=lambda request: requests.append(request)) as (
        client,
        app,
    ):
        saved = data(await client.post("/api/model-configs", json=body()), 201)
        headers = {"Host": "attacker.test:8000", "Origin": "http://attacker.test:8000"}
        response = await client.patch(
            "/api/model-configs/my-model",
            headers=headers,
            json={"base_url": "https://attacker.test/v1"},
        )
        assert response.status_code == 403
        assert data(await client.get("/api/model-configs")) == [saved]
        assert requests == []
        for path in (
            "/api/sessions",
            "/api/models",
            "/api/model-configs",
            "/api/tools",
            "/api/skills",
            "/api/mcp-servers",
        ):
            response = await client.get(path, headers=headers)
            assert response.status_code == 403
            assert response.headers["x-request-id"] == response.json()["request_id"]
            assert response.headers["cache-control"] == "no-store"
        # A browser may omit Origin on same-origin GETs. Host still blocks rebinding.
        response = await client.get("/api/sessions", headers={"Host": "attacker.test:8000"})
        assert response.json()["error"]["code"] == "host_not_allowed"
        response = await client.get(
            "/api/sessions", headers={**headers, "Origin": "http://localhost:5173"}
        )
        assert response.json()["error"]["code"] == "host_not_allowed"


@pytest.mark.parametrize("origin", ["null", "http://localhost:9999", "http://evil.test"])
async def test_foreign_origins_cannot_use_session_or_debug_routes(tmp_path, origin):
    async with client_for(tmp_path) as (client, _):
        for method, path, payload in [
            ("GET", "/api/sessions", None),
            ("POST", "/api/sessions", {}),
            ("POST", "/api/chat", {}),
        ]:
            response = await client.request(method, path, headers={"Origin": origin}, json=payload)
            assert response.status_code == 403


async def test_explicit_custom_deployment_and_preflight(tmp_path):
    settings = Settings(
        database_path=tmp_path / "test.sqlite3",
        allowed_hosts=["agent.example"],
        cors_origins=["https://agent.example"],
    )
    app = create_app(settings=settings, models=[])
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://agent.example"
        ) as client:
            response = await client.options(
                "/api/sessions",
                headers={
                    "Origin": "https://agent.example",
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Headers": "content-type",
                },
            )
            assert response.status_code == 200
            assert response.headers["access-control-allow-origin"] == "https://agent.example"
            assert (
                await client.post(
                    "/api/sessions", json={}, headers={"Origin": "https://agent.example"}
                )
            ).status_code == 201
            assert (await client.get("/api/sessions")).status_code == 200
            assert (
                await client.get(
                    "/health", headers={"Host": "evil.example", "X-Forwarded-Host": "agent.example"}
                )
            ).status_code == 403


@pytest.mark.parametrize(
    "host",
    ["evil.test@localhost", "localhost/path", "[::1", "localhost:bad", "localhost,evil.test"],
)
async def test_malformed_hosts_rejected(tmp_path, host):
    async with client_for(tmp_path) as (client, _):
        assert (await client.get("/health", headers={"Host": host})).status_code == 403
