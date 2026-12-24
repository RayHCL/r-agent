import httpx
import pytest
from test_session_api import api, data

from app import diagnostics
from app.config import Settings


async def test_report_separates_process_health_and_dependencies(tmp_path, monkeypatch):
    async def docker(_):
        return diagnostics.check("docker", "error", "Docker 未响应", code="docker_unavailable")

    async def sandbox(_):
        return diagnostics.check("sandbox", "error", "沙箱超时")

    monkeypatch.setattr(diagnostics, "docker_check", docker)
    monkeypatch.setattr(diagnostics, "sandbox_check", sandbox)
    async with api(tmp_path) as (client, _):
        report = data(await client.get("/api/diagnostics"))
        checks = {item["id"]: item for item in report["checks"]}
        assert checks["backend"]["status"] == checks["database"]["status"] == "ok"
        assert checks["docker"]["code"] == "docker_unavailable"
        assert checks["models"]["status"] == "configured"
        assert checks["mcp"]["status"] == "unchecked"
        assert report["checked_at"]


@pytest.mark.parametrize(
    "status,code", [(401, "sandbox_auth_failed"), (503, "sandbox_unavailable"), (200, "")]
)
async def test_sandbox_probe_sanitizes_errors_and_uses_saved_credentials(monkeypatch, status, code):
    factory = httpx.AsyncClient
    observed = []

    def handler(request):
        observed.append(request)
        return httpx.Response(status, json={"items": [], "private": "do-not-echo"})

    monkeypatch.setattr(
        diagnostics.httpx,
        "AsyncClient",
        lambda **kwargs: factory(transport=httpx.MockTransport(handler)),
    )
    result = await diagnostics.sandbox_check(Settings(opensandbox_api_key="private-key"))
    assert result["code"] == code
    assert observed[0].headers["OPEN-SANDBOX-API-KEY"] == "private-key"
    assert "private" not in str(result) and "do-not-echo" not in str(result)


async def test_docker_image_missing_is_distinct_from_engine_down(tmp_path, monkeypatch):
    factory = httpx.AsyncClient

    def handler(request):
        if request.url.path == "/_ping":
            return httpx.Response(200, text="OK")
        return httpx.Response(404, text="private-daemon-error")

    monkeypatch.setattr(
        diagnostics.httpx,
        "AsyncClient",
        lambda **kwargs: factory(transport=httpx.MockTransport(handler)),
    )
    result = await diagnostics.docker_check(
        Settings(opensandbox_docker_socket=tmp_path / "docker.sock")
    )
    assert result["code"] == "sandbox_image_missing"
    assert "private" not in str(result)
