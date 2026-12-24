"""Execution coverage through the single persistent Agent API."""

import json

import httpx
import pytest
from model_helpers import model_stream, tool_call
from test_session_api import api, create_body, data, error, events, session, submit, wait_terminal

from app.prompt_security import data_envelope
from app.tools import EchoInput, RegisteredTool, ToolRegistry


async def test_tool_discovery_and_configurable_step_schema(tmp_path):
    async with api(tmp_path, lambda _: pytest.fail("Discovery called model")) as (client, _):
        tools = (await client.get("/api/tools")).json()
        assert "contract_version" not in tools
        assert {tool["name"] for tool in tools["data"]} == {
            "echo",
            "list_files",
            "read_file",
            "search_text",
            "ocr_file",
        }
        assert tools["data"][0]["parameters"]["type"] == "object"
        schema = (await client.get("/openapi.json")).json()
        request_ref = schema["paths"]["/api/sessions/{session_id}/runs"]["post"]["requestBody"][
            "content"
        ]["application/json"]["schema"]["$ref"]
        request_schema = schema["components"]["schemas"][request_ref.rsplit("/", 1)[1]]
        max_steps = request_schema["properties"]["max_steps"]
        assert max_steps["anyOf"] == [{"minimum": 1, "type": "integer"}, {"type": "null"}]
        assert "max_steps" not in request_schema["required"]
        assert "default" not in max_steps
        started = schema["components"]["schemas"]["AgentStartedEvent"]
        assert started["properties"]["max_steps"]["anyOf"] == max_steps["anyOf"]
        assert "max_steps" in started["required"]


@pytest.mark.parametrize("tools", [["missing"], ["echo", "echo"], [{"name": "echo"}]])
async def test_invalid_tool_selection_never_creates_run_or_calls_model(tmp_path, tools):
    async with api(tmp_path, lambda _: pytest.fail("Invalid tool selection reached model")) as (
        client,
        _,
    ):
        conversation = await session(client)
        response = await submit(client, conversation["id"], body=create_body(tools=tools))
        assert response.status_code == 422
        assert "contract_version" not in response.json()
        assert data(await client.get(f"/api/sessions/{conversation['id']}/runs"))["items"] == []


@pytest.mark.parametrize(
    "default_max_steps,expected_steps,status",
    [(1, 1, "failed"), (24, 22, "completed"), (None, 22, "completed")],
)
async def test_omitted_step_limit_uses_server_default_including_unlimited(
    tmp_path, default_max_steps, expected_steps, status
):
    calls = 0

    def handler(_):
        nonlocal calls
        calls += 1
        assert calls <= 22
        if calls == 22:
            return model_stream({"content": "Done"})
        return model_stream(
            {"tool_calls": [tool_call(call_id=f"call_{calls}")]}, finish="tool_calls"
        )

    async with api(tmp_path, handler, default_max_steps=default_max_steps) as (client, _):
        conversation = await session(client)
        run = data(await submit(client, conversation["id"]), 202)
        assert run["config"]["max_steps"] == default_max_steps
        final = await wait_terminal(client, run["id"])
        assert final["status"] == status
        assert final["steps"] == expected_steps == calls
        assert final["tool_calls"] == expected_steps - 1
        values = events(await client.get(f"/api/runs/{run['id']}/events"))
        started = next(
            value["event"] for value in values if value["event"]["type"] == "agent.started"
        )
        assert started["max_steps"] == default_max_steps
        if status == "failed":
            assert final["error"]["code"] == "step_limit_exceeded"
            assert not any(value["event"]["type"] == "tool.started" for value in values)


@pytest.mark.parametrize(
    "call,tools,code",
    [
        (tool_call(name="unknown_tool"), ["echo"], "tool_not_allowed"),
        (tool_call(), [], "tool_not_allowed"),
        (tool_call(arguments={"bad_field": "SECRET"}), ["echo"], "invalid_tool_arguments"),
    ],
)
async def test_unexecutable_model_tool_call_fails_before_start(tmp_path, call, tools, code):
    async with api(
        tmp_path, lambda _: model_stream({"tool_calls": [call]}, finish="tool_calls")
    ) as (client, _):
        conversation = await session(client)
        run = data(await submit(client, conversation["id"], body=create_body(tools=tools)), 202)
        final = await wait_terminal(client, run["id"])
        assert final["status"] == "failed"
        assert final["error"]["code"] == code
        assert "SECRET" not in final["error"]["message"]
        values = events(await client.get(f"/api/runs/{run['id']}/events"))
        types = [value["event"]["type"] for value in values]
        assert types[-2:] == ["agent.step.failed", "agent.error"]
        assert "tool.started" not in types
        assert "tool.completed" not in types
        assert final["tool_calls"] == 0


@pytest.mark.parametrize(
    "failure_turn,status,code", [(1, 401, "upstream_auth_error"), (2, 503, "upstream_unavailable")]
)
async def test_upstream_failure_terminates_current_step_and_preserves_prior_tool_turn(
    tmp_path, failure_turn, status, code
):
    calls = 0

    def handler(_):
        nonlocal calls
        calls += 1
        if calls == failure_turn:
            return httpx.Response(status, text="SECRET provider detail")
        return model_stream({"tool_calls": [tool_call()]}, finish="tool_calls")

    async with api(tmp_path, handler) as (client, _):
        conversation = await session(client)
        run = data(await submit(client, conversation["id"]), 202)
        final = await wait_terminal(client, run["id"])
        response = await client.get(f"/api/runs/{run['id']}/events")
        values = events(response)
        assert final["status"] == "failed"
        assert calls == failure_turn
        assert values[-2]["event"]["type"] == "agent.step.failed"
        assert values[-2]["event"]["step_index"] == failure_turn
        assert final["error"]["code"] == code
        assert final["error"]["retryable"] is (status == 503)
        assert "SECRET" not in response.text
        assert (
            sum(value["event"]["type"] == "agent.step.completed" for value in values)
            == failure_turn - 1
        )


async def test_real_tool_error_is_recorded_and_model_can_recover(tmp_path):
    executions, requests = [], []

    async def fail(arguments):
        executions.append(arguments.text)
        raise RuntimeError("SECRET tool exception")

    def handler(request):
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 1:
            return model_stream({"tool_calls": [tool_call()]}, finish="tool_calls")
        assert json.loads(payload["messages"][-1]["content"]) == {
            "is_error": True,
            "content": data_envelope("tool_result", "Tool execution failed."),
        }
        return model_stream({"content": "The tool failed."})

    registry = ToolRegistry([RegisteredTool("echo", "Failing echo", EchoInput, fail)])
    async with api(tmp_path, handler, registry=registry) as (client, _):
        conversation = await session(client)
        run = data(await submit(client, conversation["id"]), 202)
        assert (await wait_terminal(client, run["id"]))["status"] == "completed"
        response = await client.get(f"/api/runs/{run['id']}/events")
        values = events(response)
        assert executions == ["hello"]
        types = [value["event"]["type"] for value in values]
        assert types.count("tool.started") == types.count("tool.completed") == 1
        assert types.count("agent.step.completed") == 2
        assert "agent.step.failed" not in types
        end = next(value["event"] for value in values if value["event"]["type"] == "tool.completed")
        assert end["status"] == "error"
        assert end["result"]["is_error"] is True
        assert end["error"]["code"] == "tool_execution_error"
        assert "SECRET" not in response.text


async def test_entire_tool_batch_is_validated_before_any_handler_executes(tmp_path):
    executions = []

    async def echo(arguments):
        executions.append(arguments.text)
        return arguments.text

    registry = ToolRegistry([RegisteredTool("echo", "Echo", EchoInput, echo)])
    calls = [
        tool_call(call_id="good"),
        tool_call(call_id="bad", index=1, arguments={"unknown": "wrong"}),
    ]
    async with api(
        tmp_path,
        lambda _: model_stream({"tool_calls": calls}, finish="tool_calls"),
        registry=registry,
    ) as (client, _):
        conversation = await session(client)
        run = data(await submit(client, conversation["id"]), 202)
        final = await wait_terminal(client, run["id"])
        assert final["error"]["code"] == "invalid_tool_arguments"
        assert final["tool_calls"] == 0
        assert executions == []
        values = events(await client.get(f"/api/runs/{run['id']}/events"))
        assert all(value["event"]["type"] != "tool.started" for value in values)


async def test_reused_tool_call_id_cannot_execute_twice(tmp_path):
    executions = []

    async def echo(arguments):
        executions.append(arguments.text)
        return arguments.text

    registry = ToolRegistry([RegisteredTool("echo", "Echo", EchoInput, echo)])
    async with api(
        tmp_path,
        lambda _: model_stream({"tool_calls": [tool_call()]}, finish="tool_calls"),
        registry=registry,
    ) as (client, _):
        conversation = await session(client)
        run = data(await submit(client, conversation["id"]), 202)
        final = await wait_terminal(client, run["id"])
        assert executions == ["hello"]
        assert final["error"]["code"] == "upstream_protocol_error"
        assert final["steps"] == 2
        assert final["tool_calls"] == 1


async def test_only_unversioned_routes_and_schemas_are_published(tmp_path):
    async with api(tmp_path) as (client, _):
        schema = (await client.get("/openapi.json")).json()
        assert all(path == "/health" or path.startswith("/api/") for path in schema["paths"])
        assert "AgentStreamEvent" not in schema["components"]["schemas"]
        assert "AgentRunRequest" not in schema["components"]["schemas"]
        assert "contract_version" not in json.dumps(schema)
        for method, path in [
            ("POST", "/v1/chat"),
            ("GET", "/v1/models"),
            ("GET", "/v1/tools"),
            ("POST", "/v1/agent/runs"),
            ("POST", "/v2/sessions"),
            ("GET", "/v2/runs/missing"),
            ("POST", "/api/agent/runs"),
        ]:
            error(await client.request(method, path, json={}), 404, "http_error")
        chat_error = await client.post("/api/chat", json={})
        session_error = await client.post("/api/sessions", json={"title": 3})
        for response in [chat_error, session_error]:
            error(response, 422, "invalid_request")
            assert set(response.json()) == {"request_id", "error"}
            assert set(response.json()["error"]) == {"code", "message", "retryable", "details"}
        response = await client.post("/api/sessions", json={})
        conversation = data(response, 201)
        assert response.headers["location"] == f"/api/sessions/{conversation['id']}"
