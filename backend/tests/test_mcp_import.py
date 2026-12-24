"""MCP JSON import stays inert, atomic, and credential-safe until explicitly enabled."""

import asyncio
import json
import logging
import re
import sqlite3

import pytest
from model_helpers import model_stream, tool_call
from test_mcp_management import (
    NATIVE_TOOLS,
    REPLACEMENT,
    SECRET,
    FakeMCP,
    api,
    body,
    catalog,
    data,
    error,
    storage_counts,
)
from test_prompt_security import approve_next
from test_session_api import create_body, events, session, submit, wait_terminal

from app.errors import GatewayError
from app.mcp_import import parse_configuration

IMPORT = "/api/mcp-servers/import"
URL = "https://mcp.example.test/mcp"


def source(document):
    return {"configuration": json.dumps(document, ensure_ascii=False)}


def mixed_configuration():
    return {
        "mcpServers": {
            "remote": {
                "type": "http",
                "url": URL,
                "enabled": True,
                "headers": {"Authorization": f"Bearer {SECRET}"},
            },
            "local": {
                "command": "node",
                "args": ["server.js", "--stdio"],
                "env": {"TOKEN": REPLACEMENT},
                "disabled": False,
            },
        }
    }


@pytest.mark.parametrize(
    "document,identifier,transport",
    [
        ({"mcpServers": {"remote": {"url": URL}}}, "remote", "streamable_http"),
        ({"remote": {"url": URL}}, "remote", "streamable_http"),
        ({"id": "remote", "url": URL}, "remote", "streamable_http"),
        ({"name": "local", "command": "node", "args": ["server.js"]}, "local", "stdio"),
        ({"Human display name": {"id": "explicit", "command": "node"}}, "explicit", "stdio"),
        ({"url": {"command": "node"}}, "url", "stdio"),
    ],
)
def test_parser_accepts_supported_shapes_and_infers_transport(document, identifier, transport):
    parsed = parse_configuration(json.dumps(document))
    assert len(parsed.servers) == 1
    server = parsed.servers[0]
    assert server.id == identifier and server.transport == transport
    assert server.enabled is False
    assert parsed.warnings and all(isinstance(warning, str) for warning in parsed.warnings)


@pytest.mark.parametrize("field", ["type", "transport"])
@pytest.mark.parametrize(
    "alias,expected",
    [
        ("stdio", "stdio"),
        ("http", "streamable_http"),
        ("streamable_http", "streamable_http"),
        ("streamable-http", "streamable_http"),
        ("sse", "sse"),
    ],
)
def test_parser_normalizes_supported_transport_aliases(field, alias, expected):
    config = {"command": "node"} if expected == "stdio" else {"url": URL}
    config[field] = alias
    server = parse_configuration(json.dumps({"remote": config})).servers[0]
    assert server.transport == expected


@pytest.mark.parametrize("accept", ["Accept", "accept", "ACCEPT"])
@pytest.mark.parametrize(
    "value", ["application/json, text/event-stream", "TEXT/EVENT-STREAM, application/json"]
)
def test_import_accepts_sdk_default_headers_and_preserves_authorization(accept, value):
    document = {
        "mcpServers": {
            "example-platform": {
                "type": "http",
                "url": URL,
                "headers": {
                    accept: value,
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {SECRET}",
                },
            }
        }
    }
    parsed = parse_configuration(json.dumps(document))
    server = parsed.servers[0]
    assert server.transport == "streamable_http" and server.enabled is False
    assert list(server.headers) == ["Authorization"]
    assert server.headers["Authorization"].get_secret_value() == f"Bearer {SECRET}"
    assert any("MCP client sets them automatically" in warning for warning in parsed.warnings)
    assert SECRET not in repr(parsed)


@pytest.mark.parametrize(
    "headers",
    [
        {"Accept": "text/html"},
        {"Content-Type": "application/xml"},
        {"Accept": "application/json, text/event-stream\r\n"},
        {"Accept": 12},
        {
            "Accept": "application/json, text/event-stream",
            "accept": "application/json, text/event-stream",
        },
        {"Accept": "application/json, text/event-stream", "Host": "elsewhere.example"},
        {"Accept": "application/json, text/event-stream", "Mcp-Session-Id": SECRET},
        {"Content-Type": "application/json", "Transfer-Encoding": "chunked"},
        {
            "Accept": "application/json, text/event-stream",
            **{f"X-Test-{i}": "test" for i in range(100)},
        },
    ],
)
def test_default_header_normalization_keeps_header_validation(headers):
    with pytest.raises(GatewayError) as raised:
        parse_configuration(json.dumps({"remote": {"url": URL, "headers": headers}}))
    assert raised.value.detail.code == "mcp_import_invalid"
    assert SECRET not in raised.value.detail.model_dump_json()


@pytest.mark.parametrize(
    "name", ["搜索服务", "Search tools", "service.example", "-prefix", "a" * 33]
)
def test_generated_ids_are_stable_safe_and_name_is_preserved(name):
    document = json.dumps({name: {"url": URL}}, ensure_ascii=False)
    first = parse_configuration(document)
    second = parse_configuration(document)
    assert first.servers[0].id == second.servers[0].id
    assert first.servers[0].name == name
    assert re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,31}", first.servers[0].id)
    other = parse_configuration(json.dumps({name + "-other": {"url": URL}}))
    assert other.servers[0].id != first.servers[0].id


def test_valid_map_keys_and_explicit_ids_take_precedence_over_display_name():
    key = "A" * 32
    parsed = parse_configuration(json.dumps({key: {"name": "Friendly name", "url": URL}}))
    assert parsed.servers[0].id == key
    assert parsed.servers[0].name == "Friendly name"
    parsed = parse_configuration(json.dumps({"a" * 150: {"name": "Short label", "url": URL}}))
    assert parsed.servers[0].name == "Short label"
    parsed = parse_configuration(
        json.dumps({"map-id": {"id": "explicit", "name": "Label", "url": URL}})
    )
    assert parsed.servers[0].id == "explicit"


@pytest.mark.parametrize("identifier", ["", "-bad", "中文", "has space", "x" * 33, 123, None])
def test_invalid_explicit_ids_are_rejected_instead_of_rewritten(identifier):
    with pytest.raises(GatewayError) as raised:
        parse_configuration(json.dumps({"valid-key": {"id": identifier, "url": URL}}))
    assert raised.value.detail.code == "mcp_import_invalid"


@pytest.mark.parametrize(
    "document",
    [
        {},
        [],
        None,
        {"mcpServers": {}},
        {"mcpServers": []},
        {"mcpServers": {"a": {"url": URL}}, "other": SECRET},
        {"url": URL},
        {"remote": {"url": URL, "cwd": SECRET}},
        {"remote": {"url": URL, "oauth": {"clientSecret": SECRET}}},
        {"remote": {"url": URL, SECRET: True}},
        {"remote": {"url": URL, "command": "node"}},
        {"remote": {"type": "stdio", "url": URL}},
        {"remote": {"type": "http", "command": "node"}},
        {"remote": {"type": "stdio", "command": "node", "headers": {}}},
        {"remote": {"url": URL, "env": {}}},
        {"remote": {"url": URL, "args": []}},
        {"remote": {"url": URL, "type": "websocket"}},
        {"remote": {"url": URL, "type": "sse", "transport": "stdio"}},
        {"remote": {"url": URL, "enabled": "true"}},
        {"remote": {"url": URL, "disabled": 0}},
        {"remote": {"command": "node", "args": "--stdio"}},
        {"remote": {"url": URL, "headers": {"Authorization": 12}}},
        {"remote": {"url": URL + "?token=" + SECRET}},
        {"one": {"id": "same", "url": URL}, "two": {"id": "same", "command": "node"}},
        {f"server-{index}": {"url": URL} for index in range(21)},
    ],
)
def test_invalid_configuration_is_rejected_without_echoing_source(document):
    with pytest.raises(GatewayError) as raised:
        parse_configuration(json.dumps(document))
    assert raised.value.detail.code == "mcp_import_invalid"
    assert SECRET not in raised.value.detail.model_dump_json()


@pytest.mark.parametrize(
    "document",
    [
        {"remote": {"command": "${COMMAND}"}},
        {"remote": {"command": "node", "args": ["${HOME}/server.js"]}},
        {"remote": {"command": "node", "env": {"TOKEN": "${TOKEN}"}}},
        {"remote": {"url": URL, "headers": {"Authorization": "Bearer ${TOKEN}"}}},
        {"remote": {"url": "https://${HOST}/mcp"}},
        {"${NAME}": {"url": URL}},
    ],
)
def test_import_does_not_silently_resolve_variable_placeholders(document):
    with pytest.raises(GatewayError) as raised:
        parse_configuration(json.dumps(document))
    assert raised.value.detail.code == "mcp_import_invalid"


@pytest.mark.parametrize(
    "configuration",
    [
        '{"remote":{"url":"' + URL + '"},"remote":{"command":"node"}}',
        '{"remote":{"url":"' + URL + '","headers":{"X-Token":"' + SECRET + '","X-Token":"x"}}}',
        '{"remote":{"url":"' + URL + '","timeout_seconds":NaN}}',
        '{"remote":{"url":"' + URL + '","timeout_seconds":Infinity}}',
        '{"remote":{"url":"' + URL + '","timeout_seconds":1e9999}}',
        '{"remote":{"url":"' + URL + '","name":"\\ud800"}}',
        '{"remote":{"url":"' + URL + '","name":"\\u0000"}}',
        '{"remote":{"url":"' + URL + '","env":' + "[" * 30 + "0" + "]" * 30 + "}}",
        '{"remote":',
        "\ud800",
    ],
)
def test_strict_json_duplicate_keys_numbers_unicode_and_depth(configuration):
    with pytest.raises(GatewayError) as raised:
        parse_configuration(configuration)
    assert raised.value.detail.code == "mcp_import_invalid"
    assert SECRET not in raised.value.detail.model_dump_json()


def test_configuration_limit_counts_utf8_bytes_and_accepts_twenty_servers():
    parsed = parse_configuration(json.dumps({f"server-{i}": {"url": URL} for i in range(20)}))
    assert len(parsed.servers) == 20
    oversized = json.dumps({"remote": {"url": URL, "name": "界" * 90000}}, ensure_ascii=False)
    assert len(oversized) < 256 * 1024 < len(oversized.encode())
    with pytest.raises(GatewayError) as raised:
        parse_configuration(oversized)
    assert raised.value.detail.code == "mcp_import_too_large"


async def test_preview_is_redacted_disabled_and_does_not_write_discover_or_register(
    tmp_path, caplog
):
    caplog.set_level(logging.INFO)
    async with api(tmp_path) as (client, _, fake):
        before = storage_counts(tmp_path)
        configuration = mixed_configuration()
        configuration["mcpServers"]["remote"]["headers"]["Accept"] = (
            "application/json, text/event-stream"
        )
        preview = data(await client.post(IMPORT + "/preview", json=source(configuration)))
        assert preview["conflicts"] == []
        assert preview["warnings"] and all(isinstance(item, str) for item in preview["warnings"])
        servers = {item["id"]: item for item in preview["servers"]}
        assert set(servers) == {"remote", "local"}
        assert all(
            not item["enabled"] and item["tools"] == [] and item["tool_count"] == 0
            for item in servers.values()
        )
        assert servers["remote"]["header_names"] == ["Authorization"]
        assert servers["local"]["env_names"] == ["TOKEN"]
        assert all("headers" not in item and "env" not in item for item in servers.values())
        assert data(await client.get("/api/mcp-servers")) == []
        assert {tool["name"] for tool in await catalog(client)} == NATIVE_TOOLS
        assert storage_counts(tmp_path) == before
        assert fake.discoveries == fake.calls == fake.disconnected == []
        assert SECRET not in caplog.text and REPLACEMENT not in caplog.text


async def test_commit_persists_all_servers_disabled_and_only_explicit_enable_calls_mcp(tmp_path):
    async with api(tmp_path) as (client, _, fake):
        configuration = mixed_configuration()
        configuration["mcpServers"]["remote"]["headers"].update(
            {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        )
        imported = data(await client.post(IMPORT, json=source(configuration)), 201)
        saved = imported["servers"]
        assert all(not item["enabled"] for item in saved)
        assert fake.discoveries == fake.calls == fake.disconnected == []
        assert {tool["name"] for tool in await catalog(client)} == NATIVE_TOOLS

    async with api(tmp_path) as (client, _, fake):
        assert sorted(
            data(await client.get("/api/mcp-servers")), key=lambda item: item["id"]
        ) == sorted(saved, key=lambda item: item["id"])
        assert fake.discoveries == []
        draft = {
            "saved_server_id": "remote",
            "name": "remote",
            "transport": "streamable_http",
            "url": URL,
        }
        tested = data(await client.post("/api/mcp-servers/test", json=draft))
        assert tested["ok"] is True
        assert fake.discoveries[-1].headers == {"Authorization": f"Bearer {SECRET}"}
        assert {tool["name"] for tool in await catalog(client)} == NATIVE_TOOLS
        enabled = data(await client.patch("/api/mcp-servers/remote", json={"enabled": True}))
        assert enabled["enabled"] is True and enabled["tool_count"] == 1
        assert enabled["tools"][0]["name"] in {tool["name"] for tool in await catalog(client)}
        data(await client.patch("/api/mcp-servers/local", json={"enabled": True}))
        assert fake.discoveries[-1].env == {"TOKEN": REPLACEMENT}
        assert fake.discoveries[-1].command == "node"
        assert fake.discoveries[-1].args == ["server.js", "--stdio"]


async def test_imported_server_runs_through_agent_after_explicit_enable(tmp_path):
    requests = []
    remote_name = None

    def provider(request):
        requests.append(json.loads(request.content))
        return (
            model_stream({"tool_calls": [tool_call(name=remote_name)]}, finish="tool_calls")
            if len(requests) == 1
            else model_stream({"content": "Imported MCP works"})
        )

    async with api(tmp_path, provider=provider) as (client, _, fake):
        data(await client.post(IMPORT, json=source({"remote": {"url": URL}})), 201)
        enabled = data(await client.patch("/api/mcp-servers/remote", json={"enabled": True}))
        remote_name = enabled["tools"][0]["name"]
        created = await session(client)
        run = data(await submit(client, created["id"], body=create_body(tools=[remote_name])), 202)
        await approve_next(client, run["id"])
        final = await wait_terminal(client, run["id"])
        assert final["status"] == "completed" and final["tool_calls"] == 1
        assert fake.calls[0][1:] == ("echo.remote", {"text": "hello"})
        replay = events(await client.get(f"/api/runs/{run['id']}/events"))
        assert [
            event["event"]["type"] for event in replay if event["event"]["type"].startswith("tool.")
        ] == ["tool.started", "tool.completed"]


async def test_preview_reports_conflicts_and_commit_never_partially_replaces_existing(tmp_path):
    async with api(tmp_path) as (client, _, fake):
        existing = data(await client.post("/api/mcp-servers", json=body(enabled=True)), 201)
        before_catalog = await catalog(client)
        before = storage_counts(tmp_path)
        document = {
            "new-server": {"command": "node"},
            "remote": {"url": "https://replacement.test/mcp"},
        }
        preview = data(await client.post(IMPORT + "/preview", json=source(document)))
        assert preview["conflicts"] == ["remote"]
        assert len(preview["servers"]) == 2
        error(await client.post(IMPORT, json=source(document)), 409, "mcp_server_exists")
        assert data(await client.get("/api/mcp-servers")) == [existing]
        assert await catalog(client) == before_catalog
        assert storage_counts(tmp_path) == before
        assert len(fake.discoveries) == 1


@pytest.mark.parametrize("endpoint", [IMPORT, IMPORT + "/preview"])
@pytest.mark.parametrize("placement", ["same_name", "cross_name", "cross_args", "credential_key"])
async def test_preview_and_commit_do_not_publish_credentials_mirrored_in_public_fields(
    tmp_path, endpoint, placement
):
    document = mixed_configuration()["mcpServers"]
    if placement == "same_name":
        document["remote"]["name"] = SECRET
    elif placement == "cross_name":
        document["local"]["name"] = SECRET
    elif placement == "cross_args":
        document["local"]["args"] = [SECRET]
    else:
        document["remote"]["headers"][SECRET] = "public-mirror-value"
    async with api(tmp_path) as (client, _, fake):
        error(await client.post(endpoint, json=source(document)), 422, "mcp_import_invalid")
        assert data(await client.get("/api/mcp-servers")) == []
        assert fake.discoveries == fake.calls == []


async def test_concurrent_overlapping_imports_commit_one_whole_batch(tmp_path):
    first = source({"shared": {"url": URL}, "only-first": {"command": "node"}})
    second = source({"shared": {"command": "python"}, "only-second": {"url": URL}})
    async with api(tmp_path) as (client, _, fake):
        responses = await asyncio.gather(
            client.post(IMPORT, json=first), client.post(IMPORT, json=second)
        )
        assert sorted(response.status_code for response in responses) == [201, 409]
        winner = next(response for response in responses if response.status_code == 201)
        saved = data(winner, 201)["servers"]
        loser = next(response for response in responses if response.status_code == 409)
        error(loser, 409, "mcp_server_exists")
        assert sorted(
            data(await client.get("/api/mcp-servers")), key=lambda item: item["id"]
        ) == sorted(saved, key=lambda item: item["id"])
        assert len(saved) == 2
        assert fake.discoveries == fake.calls == []


async def test_import_waits_for_concurrent_create_and_preserves_its_enabled_catalog(tmp_path):
    fake, entered, release = FakeMCP(), asyncio.Event(), asyncio.Event()

    async def discover(_):
        entered.set()
        await release.wait()
        return fake.tools

    fake.discovery_handler = discover
    async with api(tmp_path, mcp=fake) as (client, _, _):
        create = asyncio.create_task(client.post("/api/mcp-servers", json=body(enabled=True)))
        await asyncio.wait_for(entered.wait(), 2)
        importing = asyncio.create_task(
            client.post(IMPORT, json=source({"remote": {"url": URL}, "fresh": {"command": "node"}}))
        )
        await asyncio.sleep(0)
        release.set()
        existing = data(await create, 201)
        error(await importing, 409, "mcp_server_exists")
        assert data(await client.get("/api/mcp-servers")) == [existing]
        assert existing["tools"][0]["name"] in {tool["name"] for tool in await catalog(client)}


async def test_batch_sql_failure_rolls_back_earlier_insert_and_live_catalog(tmp_path):
    async with api(tmp_path) as (client, _, fake):
        with sqlite3.connect(tmp_path / "mcp.sqlite3") as db:
            db.execute(
                "CREATE TRIGGER reject_second BEFORE INSERT ON mcp_servers "
                "WHEN NEW.id='second' BEGIN "
                "SELECT RAISE(ABORT, 'test-only insert failure'); END"
            )
        before = storage_counts(tmp_path)
        response = await client.post(
            IMPORT, json=source({"first": {"command": "node"}, "second": {"url": URL}})
        )
        error(response, 409, "mcp_server_exists")
        assert data(await client.get("/api/mcp-servers")) == []
        assert storage_counts(tmp_path) == before
        assert fake.discoveries == fake.calls == []


async def test_cancellation_after_batch_commit_still_publishes_every_saved_server(
    tmp_path, monkeypatch
):
    committed, release = asyncio.Event(), asyncio.Event()
    async with api(tmp_path) as (client, app, fake):
        original = app.state.repository.insert_mcp_configurations

        async def commit_then_wait(values):
            await original(values)
            committed.set()
            await release.wait()

        monkeypatch.setattr(app.state.repository, "insert_mcp_configurations", commit_then_wait)
        task = asyncio.create_task(client.post(IMPORT, json=source(mixed_configuration())))
        await asyncio.wait_for(committed.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        saved = data(await client.get("/api/mcp-servers"))
        assert {item["id"] for item in saved} == {"remote", "local"}
        assert all(not item["enabled"] for item in saved)
        assert fake.discoveries == fake.calls == []
    async with api(tmp_path) as (client, _, _):
        assert sorted(
            data(await client.get("/api/mcp-servers")), key=lambda item: item["id"]
        ) == sorted(saved, key=lambda item: item["id"])


async def test_cancel_before_import_lock_does_not_write_any_server(tmp_path):
    async with api(tmp_path) as (client, app, fake):
        async with app.state.service.configuration_lock:
            task = asyncio.create_task(client.post(IMPORT, json=source(mixed_configuration())))
            await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert data(await client.get("/api/mcp-servers")) == []
        assert fake.discoveries == fake.calls == []


@pytest.mark.parametrize("endpoint", [IMPORT, IMPORT + "/preview"])
async def test_import_enforces_origin_content_type_strict_envelope_and_size(tmp_path, endpoint):
    valid = source({"remote": {"url": URL}})
    async with api(tmp_path) as (client, _, fake):
        error(
            await client.post(endpoint, json=valid, headers={"origin": "https://untrusted.test"}),
            403,
            "origin_not_allowed",
        )
        error(
            await client.post(
                endpoint, content=json.dumps(valid), headers={"content-type": "text/plain"}
            ),
            415,
        )
        invalid_bodies = [
            "{}",
            "[]",
            '{"configuration":{}}',
            json.dumps({**valid, SECRET: SECRET}),
            '{"configuration":"{}","configuration":"' + SECRET + '"}',
            '{"configuration":NaN}',
        ]
        for content in invalid_bodies:
            error(
                await client.post(
                    endpoint, content=content, headers={"content-type": "application/json"}
                ),
                422,
                "mcp_import_invalid",
            )
        error(
            await client.post(endpoint, json={"configuration": " " * (256 * 1024 + 1)}),
            413,
            "mcp_import_too_large",
        )
        error(
            await client.post(
                endpoint, content=b"\xff", headers={"content-type": "application/json"}
            ),
            422,
            "mcp_import_invalid",
        )
        assert data(await client.get("/api/mcp-servers")) == []
        assert fake.discoveries == fake.calls == []


async def test_import_routes_are_documented_and_accept_allowed_local_origin(tmp_path):
    async with api(tmp_path) as (client, _, _):
        schema = (await client.get("/openapi.json")).json()
        for endpoint in [IMPORT, IMPORT + "/preview"]:
            request = schema["paths"][endpoint]["post"]["requestBody"]["content"][
                "application/json"
            ]["schema"]
            assert request["required"] == ["configuration"]
            assert request["additionalProperties"] is False
        preview = data(
            await client.post(
                IMPORT + "/preview",
                json=source({"remote": {"url": URL}}),
                headers={"origin": "http://localhost:5173"},
            )
        )
        assert preview["servers"][0]["id"] == "remote"
