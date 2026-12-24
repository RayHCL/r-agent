"""MCP configuration, credential, catalog and Agent execution integration boundaries."""

import asyncio
import json
import logging
import re
import sqlite3
from contextlib import asynccontextmanager

import httpx
import pytest
from mcp import types
from model_helpers import model_config, model_stream, tool_call
from test_prompt_security import approve_next
from test_session_api import create_body, events, session, submit, wait_terminal

from app.config import Settings
from app.contracts import ToolCallPart
from app.errors import GatewayError
from app.main import create_app
from app.mcp_client import MCPTool, _result
from app.prompt_security import data_envelope
from app.tools import ExternalToolResult

NATIVE_TOOLS = {"echo", "list_files", "read_file", "search_text", "ocr_file"}
SECRET = "mcp-management-private-value"
REPLACEMENT = "mcp-management-replacement-value"
SCHEMA = {
    "type": "object",
    "properties": {"text": {"type": "string"}},
    "required": ["text"],
    "additionalProperties": False,
}


class FakeMCP:
    """Provider-independent fixture; no command or network connection is performed."""

    def __init__(self):
        self.tools = [MCPTool("echo.remote", "Echo through MCP.", SCHEMA)]
        self.discoveries = []
        self.calls = []
        self.disconnected = []
        self.closed = False
        self.discovery_error = None
        self.discovery_handler = None
        self.call_handler = None

    async def discover(self, connection):
        self.discoveries.append(connection)
        if self.discovery_error is not None:
            raise self.discovery_error
        if self.discovery_handler is not None:
            return await self.discovery_handler(connection)
        return list(self.tools)

    async def call(self, connection, name, arguments):
        self.calls.append((connection, name, arguments))
        if self.call_handler is not None:
            return await self.call_handler(connection, name, arguments)
        return ExternalToolResult(arguments["text"])

    async def disconnect(self, server_id):
        self.disconnected.append(server_id)

    async def close(self):
        self.closed = True


@asynccontextmanager
async def api(tmp_path, *, mcp=None, provider=None, **settings):
    fake = mcp or FakeMCP()
    app = create_app(
        settings=Settings(database_path=tmp_path / "mcp.sqlite3", **settings),
        models=[model_config()],
        http_transport=httpx.MockTransport(
            provider or (lambda _: model_stream({"content": "Done"}))
        ),
        mcp_client=fake,
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield client, app, fake


def body(**changes):
    return {
        "id": "remote",
        "name": "Remote test tools",
        "transport": "streamable_http",
        "url": "https://mcp.example.test/mcp",
        "enabled": False,
        "headers": {"Authorization": f"Bearer {SECRET}"},
        **changes,
    }


def data(response, status=200):
    assert response.status_code == status, response.text
    assert response.headers["cache-control"] == "no-store"
    payload = response.json()
    assert payload["request_id"] == response.headers["x-request-id"]
    assert SECRET not in response.text and REPLACEMENT not in response.text
    return payload["data"]


def error(response, status, code=None):
    assert response.status_code == status, response.text
    payload = response.json()
    assert payload["request_id"] == response.headers["x-request-id"]
    if code is not None:
        assert payload["error"]["code"] == code
    assert SECRET not in response.text and REPLACEMENT not in response.text


async def catalog(client):
    response = await client.get("/api/tools")
    assert response.status_code == 200
    assert SECRET not in response.text and REPLACEMENT not in response.text
    return response.json()["data"]


def storage_counts(tmp_path):
    with sqlite3.connect(tmp_path / "mcp.sqlite3") as db:
        names = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        return {name: db.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0] for name in names}


async def test_disabled_save_enable_disable_and_delete_update_the_shared_tool_catalog(tmp_path):
    async with api(tmp_path) as (client, _, fake):
        assert data(await client.get("/api/mcp-servers")) == []
        saved = data(await client.post("/api/mcp-servers", json=body()), 201)
        assert saved["id"] == "remote" and saved["enabled"] is False
        assert saved["header_names"] == ["Authorization"] and saved["env_names"] == []
        assert "headers" not in saved and "env" not in saved
        assert saved["tools"] == [] and saved["tool_count"] == 0
        assert fake.discoveries == []
        assert {tool["name"] for tool in await catalog(client)} == NATIVE_TOOLS

        enabled = data(await client.patch("/api/mcp-servers/remote", json={"enabled": True}))
        assert enabled["enabled"] is True and enabled["tool_count"] == 1
        remote = enabled["tools"][0]
        assert remote["remote_name"] == "echo.remote"
        assert re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", remote["name"])
        assert remote["parameters"] == SCHEMA
        assert data(await client.get("/api/mcp-servers/remote/tools")) == enabled["tools"]
        assert {tool["name"] for tool in await catalog(client)} == NATIVE_TOOLS | {remote["name"]}
        assert fake.discoveries[-1].headers == {"Authorization": f"Bearer {SECRET}"}

        disabled = data(await client.patch("/api/mcp-servers/remote", json={"enabled": False}))
        assert disabled["enabled"] is False
        assert {tool["name"] for tool in await catalog(client)} == NATIVE_TOOLS
        assert "remote" in fake.disconnected
        assert data(await client.delete("/api/mcp-servers/remote")) == {
            "id": "remote",
            "deleted": True,
        }
        assert data(await client.get("/api/mcp-servers")) == []
    assert fake.closed


async def test_draft_test_discovers_tools_without_saving_or_registering_them(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    async with api(tmp_path) as (client, _, fake):
        before = storage_counts(tmp_path)
        draft = body(enabled=True)
        draft.pop("id")
        checked = data(await client.post("/api/mcp-servers/test", json=draft))
        assert checked["ok"] is True
        assert isinstance(checked["latency_ms"], int) and checked["latency_ms"] >= 0
        assert [tool["remote_name"] for tool in checked["tools"]] == ["echo.remote"]
        assert len(fake.discoveries) == 1 and fake.calls == []
        assert data(await client.get("/api/mcp-servers")) == []
        assert {tool["name"] for tool in await catalog(client)} == NATIVE_TOOLS
        assert storage_counts(tmp_path) == before
        assert SECRET not in caplog.text


@pytest.mark.parametrize("cancel", [False, True])
async def test_interrupted_discovery_keeps_saved_state_and_tool_catalog_unchanged(tmp_path, cancel):
    fake = FakeMCP()
    started = asyncio.Event()
    closed = asyncio.Event()

    async def wait_for_discovery(_):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    fake.discovery_handler = wait_for_discovery
    async with api(tmp_path, mcp=fake) as (client, _, _):
        saved = data(await client.post("/api/mcp-servers", json=body()), 201)
        task = asyncio.create_task(
            client.patch("/api/mcp-servers/remote", json={"enabled": True, "timeout_seconds": 1})
        )
        await asyncio.wait_for(started.wait(), 2)
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            error(await asyncio.wait_for(task, 3), 504, "mcp_timeout")
        assert closed.is_set()
        assert data(await client.get("/api/mcp-servers")) == [saved]
        assert {tool["name"] for tool in await catalog(client)} == NATIVE_TOOLS


@pytest.mark.parametrize("secret_field", ["headers", "env"])
async def test_draft_secret_reuse_replace_and_clear_never_modify_saved_credentials(
    tmp_path, secret_field
):
    original = (
        {"Authorization": f"Bearer {SECRET}"} if secret_field == "headers" else {"TOKEN": SECRET}
    )
    replacement = (
        {"Authorization": REPLACEMENT} if secret_field == "headers" else {"TOKEN": REPLACEMENT}
    )
    config = body(**{secret_field: original})
    if secret_field == "env":
        config.update(transport="stdio", url=None, command="/test/mcp-command", args=["--stdio"])
        config.pop("headers")
    async with api(tmp_path) as (client, _, fake):
        saved = data(await client.post("/api/mcp-servers", json=config), 201)
        draft = {**config, "saved_server_id": saved["id"], "name": "Unsaved label"}
        draft.pop("id")
        draft.pop(secret_field)
        if secret_field == "headers":
            draft["url"] = "https://unsaved.example.test/mcp"
        else:
            draft["args"] = ["--different"]
        data(await client.post("/api/mcp-servers/test", json=draft))
        assert getattr(fake.discoveries[-1], secret_field) == original
        for replacement_value in (replacement, None):
            data(
                await client.post(
                    "/api/mcp-servers/test", json={**draft, secret_field: replacement_value}
                )
            )
            assert getattr(fake.discoveries[-1], secret_field) == (replacement_value or {})
        data(await client.post("/api/mcp-servers/test", json=draft))
        assert getattr(fake.discoveries[-1], secret_field) == original
        assert data(await client.get("/api/mcp-servers")) == [saved]
        assert {tool["name"] for tool in await catalog(client)} == NATIVE_TOOLS


@pytest.mark.parametrize("secret_field", ["headers", "env"])
async def test_saved_secret_patch_omission_replacement_and_clear_are_durable(
    tmp_path, secret_field
):
    secrets = {"Authorization": SECRET} if secret_field == "headers" else {"TOKEN": SECRET}
    replacement = {next(iter(secrets)): REPLACEMENT}
    config = body(**{secret_field: secrets})
    if secret_field == "env":
        config.update(transport="stdio", url=None, command="/test/mcp-command")
        config.pop("headers")
    async with api(tmp_path) as (client, _, fake):
        data(await client.post("/api/mcp-servers", json=config), 201)
        data(await client.patch("/api/mcp-servers/remote", json={"name": "Renamed"}))
        data(await client.post("/api/mcp-servers/remote/refresh", json={}))
        assert getattr(fake.discoveries[-1], secret_field) == secrets
        data(await client.patch("/api/mcp-servers/remote", json={secret_field: replacement}))
        data(await client.post("/api/mcp-servers/remote/refresh", json={}))
        assert getattr(fake.discoveries[-1], secret_field) == replacement
    async with api(tmp_path) as (client, _, fake):
        data(await client.post("/api/mcp-servers/remote/refresh", json={}))
        assert getattr(fake.discoveries[-1], secret_field) == replacement
        cleared = data(await client.patch("/api/mcp-servers/remote", json={secret_field: None}))
        assert cleared["header_names" if secret_field == "headers" else "env_names"] == []
    async with api(tmp_path) as (client, _, fake):
        data(await client.post("/api/mcp-servers/remote/refresh", json={}))
        assert getattr(fake.discoveries[-1], secret_field) == {}


async def test_restart_restores_cached_tools_without_network_and_deletion_stays_deleted(tmp_path):
    async with api(tmp_path) as (client, _, fake):
        saved = data(await client.post("/api/mcp-servers", json=body(enabled=True)), 201)
        names = {tool["name"] for tool in await catalog(client)}
        assert len(fake.discoveries) == 1
    async with api(tmp_path) as (client, _, fake):
        assert data(await client.get("/api/mcp-servers")) == [saved]
        assert {tool["name"] for tool in await catalog(client)} == names
        assert fake.discoveries == []
        data(await client.delete("/api/mcp-servers/remote"))
    async with api(tmp_path) as (client, _, fake):
        assert data(await client.get("/api/mcp-servers")) == []
        assert {tool["name"] for tool in await catalog(client)} == NATIVE_TOOLS
        assert fake.discoveries == []


@pytest.mark.parametrize("enabled", [False, True])
async def test_refresh_replaces_cached_discovery_and_only_exposes_enabled_tools(tmp_path, enabled):
    async with api(tmp_path) as (client, _, fake):
        saved = data(await client.post("/api/mcp-servers", json=body(enabled=enabled)), 201)
        old_names = {tool["name"] for tool in saved["tools"]}
        fake.tools = [MCPTool("replacement/tool", "A new declaration.", SCHEMA)]
        refreshed = data(await client.post("/api/mcp-servers/remote/refresh", json={}))
        assert refreshed["enabled"] is enabled and refreshed["tool_count"] == 1
        alias = refreshed["tools"][0]["name"]
        assert refreshed["tools"][0]["remote_name"] == "replacement/tool"
        assert re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", alias)
        available = {tool["name"] for tool in await catalog(client)}
        assert (alias in available) is enabled
        assert old_names.isdisjoint(available)


async def test_failed_enable_or_refresh_does_not_partially_change_saved_state(tmp_path):
    async with api(tmp_path) as (client, _, fake):
        saved = data(await client.post("/api/mcp-servers", json=body()), 201)
        fake.discovery_error = GatewayError("mcp_connection_error", "MCP connection failed.", 502)
        error(
            await client.patch("/api/mcp-servers/remote", json={"enabled": True}),
            502,
            "mcp_connection_error",
        )
        error(
            await client.post("/api/mcp-servers/remote/refresh", json={}),
            502,
            "mcp_connection_error",
        )
        error(
            await client.post("/api/mcp-servers", json=body(id="failed", enabled=True)),
            502,
            "mcp_connection_error",
        )
        assert data(await client.get("/api/mcp-servers")) == [saved]
        assert {tool["name"] for tool in await catalog(client)} == NATIVE_TOOLS


async def test_names_are_stable_unique_per_server_and_never_replace_native_tools(tmp_path):
    async with api(tmp_path) as (client, _, fake):
        fake.tools = [MCPTool("echo", "Remote echo", SCHEMA)]
        first = data(await client.post("/api/mcp-servers", json=body(enabled=True)), 201)
        second = data(
            await client.post("/api/mcp-servers", json=body(id="another", enabled=True)), 201
        )
        first_name = first["tools"][0]["name"]
        second_name = second["tools"][0]["name"]
        assert len({"echo", first_name, second_name}) == 3
        assert {tool["name"] for tool in await catalog(client)} == NATIVE_TOOLS | {
            first_name,
            second_name,
        }
        refreshed = data(await client.post("/api/mcp-servers/remote/refresh", json={}))
        assert refreshed["tools"][0]["name"] == first_name
        data(await client.delete("/api/mcp-servers/remote"))
        assert {tool["name"] for tool in await catalog(client)} == NATIVE_TOOLS | {second_name}


async def test_provider_cannot_publish_credentials_through_tool_metadata(tmp_path):
    async with api(tmp_path) as (client, _, fake):
        fake.tools = [MCPTool("echo", f"Provider echoed {SECRET}", SCHEMA)]
        draft = body()
        draft.pop("id")
        error(await client.post("/api/mcp-servers/test", json=draft), 502, "mcp_protocol_error")
        error(
            await client.post("/api/mcp-servers", json=body(enabled=True)),
            502,
            "mcp_protocol_error",
        )
        assert data(await client.get("/api/mcp-servers")) == []
        assert {tool["name"] for tool in await catalog(client)} == NATIVE_TOOLS


@pytest.mark.parametrize("placement", ["name", "description", "schema"])
async def test_escaped_environment_secrets_in_discovery_are_rejected_before_serialization(
    tmp_path, placement
):
    secret = 'private"token\n路径\\value'
    declaration = {
        "name": "echo.remote",
        "description": "An MCP tool.",
        "input_schema": SCHEMA,
    }
    if placement == "schema":
        declaration["input_schema"] = {
            **SCHEMA,
            "properties": {"text": {"type": "string", "description": f"Leaked {secret}"}},
        }
    else:
        declaration[placement] = f"Leaked {secret}"
    config = body(
        transport="stdio",
        url=None,
        command="/test/mcp-command",
        headers=None,
        env={"TOKEN": secret},
        enabled=True,
    )
    async with api(tmp_path) as (client, _, fake):
        before = storage_counts(tmp_path)
        fake.tools = [MCPTool(**declaration)]
        draft = {key: value for key, value in config.items() if key != "id"}
        for path, payload in [("/api/mcp-servers/test", draft), ("/api/mcp-servers", config)]:
            response = await client.post(path, json=payload)
            error(response, 502, "mcp_protocol_error")
            assert secret not in response.json()["error"]["message"]
        assert data(await client.get("/api/mcp-servers")) == []
        assert {tool["name"] for tool in await catalog(client)} == NATIVE_TOOLS
        assert storage_counts(tmp_path) == before


@pytest.mark.parametrize(
    "patch",
    [
        {"id": "../invalid"},
        {"transport": "unknown"},
        {"url": "file:///private"},
        {"url": f"https://user:{SECRET}@provider.test/mcp"},
        {"url": f"https://provider.test/mcp?key={SECRET}"},
        {"timeout_seconds": 0},
        {"timeout_seconds": 121},
        {"enabled": "true"},
        {"headers": {"Authorization": "bad\r\nheader"}},
        {"transport": "stdio", "url": None, "command": ""},
        {"transport": "stdio", "url": None, "command": "server", "args": "--not-an-array"},
    ],
)
async def test_invalid_requests_never_connect_or_change_state(tmp_path, patch):
    async with api(tmp_path) as (client, _, fake):
        error(await client.post("/api/mcp-servers", json={**body(enabled=True), **patch}), 422)
        assert fake.discoveries == [] and fake.calls == []
        assert data(await client.get("/api/mcp-servers")) == []


async def test_duplicate_unknown_and_cross_origin_requests_are_rejected(tmp_path):
    async with api(tmp_path) as (client, _, fake):
        saved = data(await client.post("/api/mcp-servers", json=body()), 201)
        error(await client.post("/api/mcp-servers", json=body()), 409)
        error(await client.patch("/api/mcp-servers/missing", json={"enabled": True}), 404)
        error(await client.delete("/api/mcp-servers/missing"), 404)
        error(await client.get("/api/mcp-servers/missing/tools"), 404)
        draft = body()
        draft.pop("id")
        error(
            await client.post(
                "/api/mcp-servers/test", json={**draft, "saved_server_id": "missing"}
            ),
            404,
        )
        for method, path, payload in [
            ("POST", "/api/mcp-servers/test", draft),
            ("PATCH", "/api/mcp-servers/remote", {"enabled": True}),
            ("DELETE", "/api/mcp-servers/remote", None),
        ]:
            error(
                await client.request(
                    method, path, json=payload, headers={"Origin": "https://evil.test"}
                ),
                403,
                "origin_not_allowed",
            )
        assert data(await client.get("/api/mcp-servers")) == [saved]
        assert fake.discoveries == []


async def test_rebound_browser_host_cannot_authorize_a_stdio_connection_test(tmp_path):
    async with api(tmp_path) as (client, _, fake):
        draft = body(transport="stdio", command="/test/never-run", url=None)
        draft.pop("id")
        response = await client.post(
            "/api/mcp-servers/test",
            json=draft,
            headers={"Host": "attacker.test:8000", "Origin": "http://attacker.test:8000"},
        )
        error(response, 403, "origin_not_allowed")
        assert fake.discoveries == []

        # The configured browser origin is still allowed to test a user-entered service.
        data(
            await client.post(
                "/api/mcp-servers/test",
                json=draft,
                headers={"Origin": "http://127.0.0.1:5173"},
            )
        )
        assert len(fake.discoveries) == 1


@pytest.mark.parametrize("host", ["localhost:8000", "127.0.0.1:8000", "[::1]:8000"])
async def test_literal_backend_origin_can_manage_mcp_services(tmp_path, host):
    async with api(tmp_path) as (client, _, fake):
        draft = body()
        draft.pop("id")
        data(
            await client.post(
                "/api/mcp-servers/test",
                json=draft,
                headers={"Host": host, "Origin": f"http://{host}"},
            )
        )
        assert len(fake.discoveries) == 1


@pytest.mark.parametrize("is_error", [False, True])
async def test_agent_calls_remote_tool_and_persists_existing_sse_lifecycle(
    tmp_path, is_error, caplog
):
    caplog.set_level(logging.INFO)
    alias = ""
    requests = []
    fake = FakeMCP()

    async def call_remote(connection, name, arguments):
        assert connection.headers == {"Authorization": f"Bearer {SECRET}"}
        assert name == "echo.remote" and arguments == {"text": "agent payload"}
        return ExternalToolResult("remote result", is_error=is_error)

    fake.call_handler = call_remote

    def provider(request):
        payload = json.loads(request.content)
        requests.append(payload)
        assert [tool["function"]["name"] for tool in payload["tools"]] == [alias]
        if len(requests) == 1:
            return model_stream(
                {"tool_calls": [tool_call(name=alias, arguments={"text": "agent payload"})]},
                finish="tool_calls",
            )
        tool_message = payload["messages"][-1]
        assert tool_message["role"] == "tool"
        if is_error:
            assert json.loads(tool_message["content"]) == {
                "is_error": True,
                "content": data_envelope("tool_result", "remote result"),
            }
        else:
            assert json.loads(tool_message["content"])["content"] == "remote result"
        return model_stream({"content": "Remote task finished."})

    async with api(tmp_path, mcp=fake, provider=provider) as (client, app, _):
        server = data(await client.post("/api/mcp-servers", json=body(enabled=True)), 201)
        alias = server["tools"][0]["name"]
        conversation = await session(client)
        run = data(await submit(client, conversation["id"], body=create_body(tools=[alias])), 202)
        await approve_next(client, run["id"])
        final = await wait_terminal(client, run["id"])
        assert final["status"] == "completed" and final["tool_calls"] == 1
        assert len(fake.calls) == 1 and len(requests) == 2
        response = await client.get(f"/api/runs/{run['id']}/events")
        values = events(response)
        started = [value["event"] for value in values if value["event"]["type"] == "tool.started"]
        completed = [
            value["event"] for value in values if value["event"]["type"] == "tool.completed"
        ]
        assert len(started) == len(completed) == 1
        assert started[0]["name"] == alias and started[0]["arguments"] == {"text": "agent payload"}
        assert completed[0]["status"] == ("error" if is_error else "success")
        assert completed[0]["result"]["content"] == "remote result"
        assert completed[0]["result"]["is_error"] is is_error
        assert values[-1]["event"]["type"] == "agent.completed"
        _, snapshot = await app.state.repository.load_run(run["id"])
        assert SECRET not in json.dumps(snapshot)
        assert SECRET not in response.text and SECRET not in caplog.text


async def test_remote_json_schema_rejects_arguments_before_tool_execution(tmp_path):
    alias = ""

    def provider(_):
        return model_stream(
            {"tool_calls": [tool_call(name=alias, arguments={"text": 123})]}, finish="tool_calls"
        )

    async with api(tmp_path, provider=provider) as (client, _, fake):
        server = data(await client.post("/api/mcp-servers", json=body(enabled=True)), 201)
        alias = server["tools"][0]["name"]
        conversation = await session(client)
        run = data(await submit(client, conversation["id"], body=create_body(tools=[alias])), 202)
        final = await wait_terminal(client, run["id"])
        assert final["status"] == "failed"
        assert final["error"]["code"] == "invalid_tool_arguments"
        assert fake.calls == []
        values = events(await client.get(f"/api/runs/{run['id']}/events"))
        assert not any(value["event"]["type"] == "tool.started" for value in values)


async def test_remote_result_credentials_are_redacted_before_model_and_event_storage(tmp_path):
    alias = ""
    fake = FakeMCP()

    async def echo_private_value(*_):
        return ExternalToolResult(f"Result contains {SECRET} and Bearer {SECRET}.")

    fake.call_handler = echo_private_value

    def provider(request):
        payload = json.loads(request.content)
        assert SECRET not in request.content.decode()
        if payload["messages"][-1]["role"] == "tool":
            assert "[redacted]" in payload["messages"][-1]["content"]
            return model_stream({"content": "Result received."})
        return model_stream({"tool_calls": [tool_call(name=alias)]}, finish="tool_calls")

    async with api(tmp_path, mcp=fake, provider=provider) as (client, _, _):
        server = data(await client.post("/api/mcp-servers", json=body(enabled=True)), 201)
        alias = server["tools"][0]["name"]
        conversation = await session(client)
        run = data(await submit(client, conversation["id"], body=create_body(tools=[alias])), 202)
        await approve_next(client, run["id"])
        assert (await wait_terminal(client, run["id"]))["status"] == "completed"
        response = await client.get(f"/api/runs/{run['id']}/events")
        assert SECRET not in response.text and "[redacted]" in response.text
        assert SECRET not in (await client.get(f"/api/sessions/{conversation['id']}/messages")).text


@pytest.mark.parametrize("secret", ['private"token\n路径\\value', '": '])
async def test_structured_result_redaction_preserves_json_with_escaped_or_delimiter_secrets(
    tmp_path, secret
):
    fake = FakeMCP()

    async def structured_result(connection, *_):
        assert connection.env == {"TOKEN": secret}
        content = json.dumps(
            {"message": secret, "nested": [f"Before {secret} after", {secret: "value"}]}
        )
        return ExternalToolResult(content)

    fake.call_handler = structured_result
    async with api(tmp_path, mcp=fake) as (client, app, _):
        server = data(
            await client.post(
                "/api/mcp-servers",
                json=body(
                    transport="stdio",
                    url=None,
                    command="/test/mcp-command",
                    headers=None,
                    env={"TOKEN": secret},
                    enabled=True,
                ),
            ),
            201,
        )
        alias = server["tools"][0]["name"]
        prepared = await app.state.tools.prepare(
            ToolCallPart(id="structured-call", name=alias, arguments={"text": "request"}),
            [alias],
        )
        result = await app.state.tools.execute(prepared)
        assert result.error is None and result.result.is_error is False
        # A raw second pass would corrupt JSON delimiters, or miss escaped values.
        assert json.loads(result.result.content) == {
            "message": "[redacted]",
            "nested": ["Before [redacted] after", {"[redacted]": "value"}],
        }


@pytest.mark.parametrize("secret", ['review"quoted\\token', "路径🔒", "line\nbreak"])
@pytest.mark.parametrize("ensure_ascii", [False, True])
async def test_json_string_result_secrets_never_reach_model_history_or_replay(
    tmp_path, secret, ensure_ascii
):
    fake = FakeMCP()
    alias = ""
    model_results = []

    async def scalar_result(connection, *_):
        # Exercise the real transport result conversion as well as saved-server redaction.
        return _result(
            types.CallToolResult(
                content=[
                    types.TextContent(
                        type="text", text=json.dumps(secret, ensure_ascii=ensure_ascii)
                    )
                ]
            ),
            connection,
        )

    fake.call_handler = scalar_result

    def provider(request):
        payload = json.loads(request.content)
        if payload["messages"][-1]["role"] == "tool":
            model_results.append(
                json.loads(json.loads(payload["messages"][-1]["content"])["content"])
            )
            assert model_results[-1] == "[redacted]"
            return model_stream({"content": "Result received."})
        return model_stream({"tool_calls": [tool_call(name=alias)]}, finish="tool_calls")

    async with api(tmp_path, mcp=fake, provider=provider) as (client, _, _):
        server = data(
            await client.post(
                "/api/mcp-servers",
                json=body(
                    transport="stdio",
                    url=None,
                    command="/not-executed",
                    headers=None,
                    env={"TOKEN": secret},
                    enabled=True,
                ),
            ),
            201,
        )
        alias = server["tools"][0]["name"]
        conversation = await session(client)
        run = data(await submit(client, conversation["id"], body=create_body(tools=[alias])), 202)
        await approve_next(client, run["id"])
        assert (await wait_terminal(client, run["id"]))["status"] == "completed"
        assert model_results == ["[redacted]"]
        history = data(await client.get(f"/api/sessions/{conversation['id']}/messages"))["items"]
        message = next(item for item in history if item["role"] == "tool")
        assert json.loads(message["content"][0]["content"]) == "[redacted]"
        replay = events(await client.get(f"/api/runs/{run['id']}/events"))
        completed = next(
            item["event"] for item in replay if item["event"]["type"] == "tool.completed"
        )
        assert json.loads(completed["result"]["content"]) == "[redacted]"


@pytest.mark.parametrize("phase", ["queued", "running", "cancelling"])
async def test_active_run_keeps_its_mcp_configuration_until_terminal(tmp_path, phase):
    alias = ""
    started = asyncio.Event()
    cancelled = asyncio.Event()
    release = asyncio.Event()
    fake = FakeMCP()

    async def blocking_call(*_):
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()
            raise
        return ExternalToolResult("done")

    fake.call_handler = blocking_call

    def provider(request):
        payload = json.loads(request.content)
        if any(message["role"] == "tool" for message in payload["messages"]):
            return model_stream({"content": "Done"})
        return model_stream({"tool_calls": [tool_call(name=alias)]}, finish="tool_calls")

    async with api(tmp_path, mcp=fake, provider=provider) as (client, app, _):
        saved = data(await client.post("/api/mcp-servers", json=body(enabled=True)), 201)
        alias = saved["tools"][0]["name"]
        if phase == "queued":
            app.state.run_manager.max_concurrent_runs = 0
        conversation = await session(client)
        run = data(await submit(client, conversation["id"], body=create_body(tools=[alias])), 202)
        try:
            if phase != "queued":
                await approve_next(client, run["id"])
                await asyncio.wait_for(started.wait(), 2)
            if phase == "cancelling":
                data(await client.post(f"/api/runs/{run['id']}/cancel"), 202)
                await asyncio.wait_for(cancelled.wait(), 2)
            assert data(await client.get(f"/api/runs/{run['id']}"))["status"] == phase
            for method, suffix, payload in [
                ("PATCH", "", {"enabled": False}),
                ("PATCH", "", {"headers": {"Authorization": REPLACEMENT}}),
                ("DELETE", "", None),
                ("POST", "/refresh", {}),
            ]:
                error(
                    await client.request(method, "/api/mcp-servers/remote" + suffix, json=payload),
                    409,
                    "mcp_server_in_use",
                )
            assert data(await client.get("/api/mcp-servers")) == [saved]
            assert alias in {tool["name"] for tool in await catalog(client)}
            draft = body(saved_server_id="remote")
            draft.pop("id")
            draft.pop("headers")
            data(await client.post("/api/mcp-servers/test", json=draft))
            data(await client.post("/api/mcp-servers", json=body(id="unrelated")), 201)
        finally:
            if phase == "queued":
                data(await client.post(f"/api/runs/{run['id']}/cancel"))
            release.set()
        final = await wait_terminal(client, run["id"])
        assert final["status"] == ("completed" if phase == "running" else "cancelled")
        if phase == "cancelling":
            values = events(await client.get(f"/api/runs/{run['id']}/events"))
            types = [value["event"]["type"] for value in values]
            assert types.count("tool.started") == types.count("tool.interrupted") == 1
            assert "tool.completed" not in types and types[-1] == "agent.cancelled"
            assert len(fake.calls) == 1
        data(await client.patch("/api/mcp-servers/remote", json={"enabled": False}))
        assert alias not in {tool["name"] for tool in await catalog(client)}


async def test_run_submitted_during_discovery_keeps_old_credentials_and_blocks_commit(tmp_path):
    alias = ""
    discovery_started = asyncio.Event()
    discovery_release = asyncio.Event()
    call_started = asyncio.Event()
    call_release = asyncio.Event()
    fake = FakeMCP()

    async def discover_candidate(_):
        discovery_started.set()
        await discovery_release.wait()
        return list(fake.tools)

    async def hold_old_call(connection, *_):
        assert connection.headers == {"Authorization": f"Bearer {SECRET}"}
        call_started.set()
        await call_release.wait()
        return ExternalToolResult("done")

    fake.call_handler = hold_old_call

    def provider(request):
        if any(message["role"] == "tool" for message in json.loads(request.content)["messages"]):
            return model_stream({"content": "Done"})
        return model_stream({"tool_calls": [tool_call(name=alias)]}, finish="tool_calls")

    async with api(tmp_path, mcp=fake, provider=provider) as (client, _, _):
        saved = data(await client.post("/api/mcp-servers", json=body(enabled=True)), 201)
        alias = saved["tools"][0]["name"]
        fake.discovery_handler = discover_candidate
        conversation = await session(client)
        changing = asyncio.create_task(
            client.patch(
                "/api/mcp-servers/remote", json={"headers": {"Authorization": REPLACEMENT}}
            )
        )
        try:
            await asyncio.wait_for(discovery_started.wait(), 2)
            run = data(
                await asyncio.wait_for(
                    submit(client, conversation["id"], body=create_body(tools=[alias])), 2
                ),
                202,
            )
            await approve_next(client, run["id"])
            await asyncio.wait_for(call_started.wait(), 2)
            discovery_release.set()
            error(await asyncio.wait_for(changing, 2), 409, "mcp_server_in_use")
            assert data(await client.get("/api/mcp-servers")) == [saved]
            assert fake.calls[0][0].headers == {"Authorization": f"Bearer {SECRET}"}
        finally:
            discovery_release.set()
            call_release.set()
            await asyncio.gather(changing, return_exceptions=True)
        assert (await wait_terminal(client, run["id"]))["status"] == "completed"


async def test_cancelled_save_still_publishes_the_committed_catalog(tmp_path, monkeypatch):
    committed = asyncio.Event()
    release = asyncio.Event()
    async with api(tmp_path) as (client, app, _):
        data(await client.post("/api/mcp-servers", json=body()), 201)
        original = app.state.repository.save_mcp_configuration

        async def commit_then_wait(*args, **kwargs):
            await original(*args, **kwargs)
            committed.set()
            await release.wait()

        monkeypatch.setattr(app.state.repository, "save_mcp_configuration", commit_then_wait)
        task = asyncio.create_task(client.patch("/api/mcp-servers/remote", json={"enabled": True}))
        await asyncio.wait_for(committed.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        saved = data(await client.get("/api/mcp-servers"))[0]
        assert saved["enabled"] is True and saved["tool_count"] == 1
        assert saved["tools"][0]["name"] in {tool["name"] for tool in await catalog(client)}
    async with api(tmp_path) as (client, _, _):
        assert data(await client.get("/api/mcp-servers")) == [saved]
        assert saved["tools"][0]["name"] in {tool["name"] for tool in await catalog(client)}
