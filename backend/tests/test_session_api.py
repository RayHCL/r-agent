"""Public persistence, replay, and cancellation contract integration tests."""

import asyncio
import json
from contextlib import asynccontextmanager

import httpx
import pytest
from model_helpers import model_config, model_stream, tool_call
from test_anthropic_adapter import stream_events as anthropic_stream_events
from test_openai_adapters import message_item, response_output, sse

from app.config import Settings
from app.main import create_app
from app.prompt_security import data_envelope
from app.session_contracts import CreateRun, PersistentEvent
from app.tools import EchoInput, RegisteredTool, ToolRegistry

TERMINAL = {"completed", "failed", "cancelled", "interrupted"}
TERMINAL_EVENTS = {"agent.completed", "agent.error", "agent.cancelled", "agent.interrupted"}


@asynccontextmanager
async def api(
    tmp_path, handler=None, *, registry=None, default_max_steps=8, max_concurrent_runs=4, model=None
):
    app = create_app(
        settings=Settings(
            database_path=tmp_path / "runs.sqlite3",
            default_max_steps=default_max_steps,
            max_concurrent_runs=max_concurrent_runs,
        ),
        models=[model or model_config()],
        http_transport=httpx.MockTransport(
            handler or (lambda _: model_stream({"content": "Done"}))
        ),
        tool_registry=registry,
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield client, app


def data(response, status=200):
    assert response.status_code == status, response.text
    body = response.json()
    assert "contract_version" not in body
    assert body["request_id"] == response.headers["x-request-id"]
    return body["data"]


def error(response, status, code):
    assert response.status_code == status, response.text
    body = response.json()
    assert "contract_version" not in body
    assert body["request_id"] == response.headers["x-request-id"]
    assert body["error"]["code"] == code
    return body["error"]


def create_body(**overrides):
    return {
        "input": {"role": "user", "content": [{"type": "text", "text": "Say hello"}]},
        "expected_last_message_sequence": 0,
        "model": "test",
        "tools": ["echo"],
        **overrides,
    }


async def session(client, title="Test"):
    return data(await client.post("/api/sessions", json={"title": title}), 201)


async def submit(client, session_id, *, key="submission-0001", body=None):
    return await client.post(
        f"/api/sessions/{session_id}/runs",
        headers={"Idempotency-Key": key},
        json=body if body is not None else create_body(),
    )


async def wait_terminal(client, run_id):
    async with asyncio.timeout(5):
        while True:
            run = data(await client.get(f"/api/runs/{run_id}"))
            if run["status"] in TERMINAL:
                return run
            await asyncio.sleep(0.005)


def events(response, *, first=0):
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache, no-transform"
    assert response.headers["x-accel-buffering"] == "no"
    parsed = []
    for frame in response.text.split("\n\n"):
        fields = dict(line.split(": ", 1) for line in frame.splitlines() if ": " in line)
        if "data" not in fields:
            continue
        value = json.loads(fields["data"])
        PersistentEvent.model_validate(value)
        assert "contract_version" not in value
        assert fields["event"] == value["event"]["type"]
        assert fields["id"] == f"{value['run_id']}:{value['sequence']}"
        assert value["created_at"]
        parsed.append(value)
    assert parsed
    assert [event["sequence"] for event in parsed] == list(range(first, first + len(parsed)))
    assert len({event["request_id"] for event in parsed}) == 1
    assert len({event["run_id"] for event in parsed}) == 1
    assert len({event["session_id"] for event in parsed}) == 1
    assert sum(event["event"]["type"] in TERMINAL_EVENTS for event in parsed) == 1
    assert parsed[-1]["event"]["type"] in TERMINAL_EVENTS
    return parsed


async def test_session_create_update_archive_pagination_and_no_store(tmp_path):
    async with api(tmp_path) as (client, _):
        created = data(await client.post("/api/sessions", json={}), 201)
        assert created["title"] == "新会话"
        assert created["status"] == "active"
        assert created["last_message_sequence"] == 0
        assert created["active_run_id"] is None
        assert "owner_id" not in created
        first = await session(client, "First")
        second = await session(client, "Second")
        expected = sorted(
            [created, first, second],
            key=lambda item: (item["updated_at"], item["id"]),
            reverse=True,
        )
        response = await client.get("/api/sessions", params={"limit": 1})
        page = data(response)
        assert response.headers["cache-control"] == "no-store"
        assert page["items"][0]["id"] == expected[0]["id"]
        assert page["next_cursor"]
        next_page = data(
            await client.get("/api/sessions", params={"limit": 1, "cursor": page["next_cursor"]})
        )
        assert next_page["items"][0]["id"] == expected[1]["id"]
        last_page = data(
            await client.get(
                "/api/sessions", params={"limit": 1, "cursor": next_page["next_cursor"]}
            )
        )
        assert last_page["items"][0]["id"] == expected[2]["id"]
        assert last_page["next_cursor"] is None
        error(
            await client.get(
                "/api/sessions", params={"status": "archived", "cursor": page["next_cursor"]}
            ),
            422,
            "invalid_request",
        )
        updated = data(
            await client.patch(
                f"/api/sessions/{first['id']}", json={"title": "Renamed", "status": "archived"}
            )
        )
        assert updated["title"] == "Renamed"
        assert updated["status"] == "archived"
        active = data(await client.get("/api/sessions"))
        assert first["id"] not in {item["id"] for item in active["items"]}
        archived = data(await client.get("/api/sessions", params={"status": "archived"}))
        assert [item["id"] for item in archived["items"]] == [first["id"]]
        error(await submit(client, first["id"]), 409, "session_archived")
        assert data(await client.get(f"/api/sessions/{first['id']}"))["title"] == "Renamed"
        assert (
            data(await client.patch(f"/api/sessions/{first['id']}", json={"status": "active"}))[
                "status"
            ]
            == "active"
        )
        assert data(await client.get(f"/api/sessions/{first['id']}/messages")) == {
            "items": [],
            "next_after_sequence": None,
        }


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("POST", "/api/sessions", {"owner_id": "someone"}),
        ("POST", "/api/sessions", {"title": ""}),
        ("POST", "/api/sessions", {"title": 123}),
        ("POST", "/api/sessions", {"title": "x" * 201}),
        ("GET", "/api/sessions?limit=0", None),
        ("GET", "/api/sessions?limit=201", None),
        ("GET", "/api/sessions?status=deleted", None),
        ("GET", "/api/sessions?cursor=broken", None),
    ],
)
async def test_session_validation_is_sanitized(tmp_path, method, path, body):
    async with api(tmp_path) as (client, _):
        response = await client.request(method, path, json=body)
        error(response, 422, "invalid_request")
        assert "someone" not in response.text


@pytest.mark.parametrize("body", [{}, {"title": None}, {"status": "deleted"}, {"owner_id": "x"}])
async def test_session_patch_rejects_empty_invalid_and_internal_fields(tmp_path, body):
    async with api(tmp_path) as (client, _):
        created = await session(client)
        error(
            await client.patch(f"/api/sessions/{created['id']}", json=body), 422, "invalid_request"
        )


@pytest.mark.parametrize(
    "method,path,code",
    [
        ("GET", "/api/sessions/missing", "session_not_found"),
        ("PATCH", "/api/sessions/missing", "session_not_found"),
        ("GET", "/api/sessions/missing/messages", "session_not_found"),
        ("GET", "/api/sessions/missing/runs", "session_not_found"),
        ("GET", "/api/runs/missing", "run_not_found"),
        ("GET", "/api/runs/missing/events", "run_not_found"),
        ("POST", "/api/runs/missing/cancel", "run_not_found"),
    ],
)
async def test_unknown_resources_are_404(tmp_path, method, path, code):
    async with api(tmp_path) as (client, _):
        body = {"title": "Updated"} if method == "PATCH" else None
        error(await client.request(method, path, json=body), 404, code)


async def test_two_model_turns_persist_messages_events_usage_and_replay_without_execution(tmp_path):
    requests = []

    def handler(request):
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 1:
            return model_stream(
                {"tool_calls": [tool_call()]},
                finish="tool_calls",
                usage={"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
            )
        assert len(requests) == 2
        assert payload["messages"][-1] == {
            "role": "tool",
            "tool_call_id": "call_1",
            "content": data_envelope("tool_result", "hello"),
        }
        return model_stream(
            {"content": "Done"},
            usage={"prompt_tokens": 7, "completion_tokens": 4, "total_tokens": 11},
        )

    async with api(tmp_path, handler) as (client, _):
        created = await session(client)
        response = await submit(client, created["id"])
        run = data(response, 202)
        assert response.headers["location"] == f"/api/runs/{run['id']}"
        assert run["status"] == "queued"
        assert run["last_event_sequence"] == 1
        assert run["request_id"] == response.headers["x-request-id"]
        assert run["config"]["max_steps"] == 8
        final = await wait_terminal(client, run["id"])
        assert final["status"] == "completed"
        assert final["steps"] == 2
        assert final["tool_calls"] == 1
        assert final["usage"] == {"input_tokens": 9, "output_tokens": 7, "total_tokens": 16}
        assert final["output"]["usage"]["total_tokens"] == 11
        assert final["finished_at"] is not None
        assert final["error"] is None
        sse = await client.get(f"/api/runs/{run['id']}/events")
        values = events(sse)
        assert values[0]["request_id"] == run["request_id"]
        assert values[0]["request_id"] != sse.headers["x-request-id"]
        assert values[-1]["sequence"] == final["last_event_sequence"]
        assert values[-1]["event"]["output_message_id"] == final["output_message_id"]
        assert "messages" not in values[-1]["event"]
        assert [value["event"]["type"] for value in values] == [
            "agent.queued",
            "message.created",
            "agent.started",
            "agent.step.started",
            "message.created",
            "tool_call.delta",
            "message.updated",
            "tool.started",
            "message.created",
            "tool.completed",
            "agent.step.completed",
            "agent.step.started",
            "message.created",
            "text.delta",
            "message.updated",
            "agent.step.completed",
            "agent.completed",
        ]
        messages = data(await client.get(f"/api/sessions/{created['id']}/messages"))["items"]
        assert [message["role"] for message in messages] == [
            "user",
            "assistant",
            "tool",
            "assistant",
        ]
        assert [message["sequence"] for message in messages] == [1, 2, 3, 4]
        assert messages[0]["id"] == run["input_message_id"]
        assert messages[-1]["id"] == final["output_message_id"]
        assert all(message["status"] == "completed" for message in messages)
        assert all(message["context_eligible"] and message["draft"] is None for message in messages)
        for value in values:
            if value["event"]["type"].startswith("message."):
                assert value["message_id"] == value["event"]["message"]["id"]
                assert value["step_id"] == value["event"]["message"]["step_id"]
        replay = events(
            await client.get(f"/api/runs/{run['id']}/events", params={"after": f"{run['id']}:9"}),
            first=10,
        )
        assert replay == values[10:]
        assert len(requests) == 2
        listed = data(await client.get(f"/api/sessions/{created['id']}/runs"))
        assert listed["items"] == [final]
        assert listed["next_cursor"] is None
        current_session = data(await client.get(f"/api/sessions/{created['id']}"))
        assert current_session["active_run_id"] is None
        assert current_session["last_message_sequence"] == 4


async def test_idempotency_busy_history_and_archive_precedence(tmp_path):
    entered, release = asyncio.Event(), asyncio.Event()
    model_calls = 0

    async def handler(_):
        nonlocal model_calls
        model_calls += 1
        entered.set()
        await release.wait()
        return model_stream({"content": "Done"})

    async with api(tmp_path, handler) as (client, _):
        created = await session(client)
        first = data(await submit(client, created["id"]), 202)
        await asyncio.wait_for(entered.wait(), 2)
        duplicate = await submit(client, created["id"])
        assert data(duplicate)["id"] == first["id"]
        assert duplicate.headers["idempotency-replayed"] == "true"
        error(
            await submit(client, created["id"], body=create_body(max_steps=None)),
            409,
            "idempotency_conflict",
        )
        error(await submit(client, created["id"], key="submission-0002"), 409, "session_busy")
        error(
            await client.patch(f"/api/sessions/{created['id']}", json={"status": "archived"}),
            409,
            "session_busy",
        )
        assert (
            data(await client.get(f"/api/sessions/{created['id']}"))["active_run_id"] == first["id"]
        )
        release.set()
        await wait_terminal(client, first["id"])
        error(
            await submit(client, created["id"], key="submission-0002"),
            409,
            "session_history_conflict",
        )
        data(await client.patch(f"/api/sessions/{created['id']}", json={"status": "archived"}))
        replay = await submit(client, created["id"])
        assert data(replay)["status"] == "completed"
        assert replay.headers["idempotency-replayed"] == "true"
        assert model_calls == 1
        assert len(data(await client.get(f"/api/sessions/{created['id']}/messages"))["items"]) == 2


@pytest.mark.parametrize(
    "overrides",
    [
        {"input": {"role": "assistant", "content": [{"type": "text", "text": "x"}]}},
        {"input": {"role": "user", "content": []}},
        {"expected_last_message_sequence": -1},
        {"expected_last_message_sequence": True},
        {"max_steps": 0},
        {"max_steps": -1},
        {"max_steps": True},
        {"max_steps": 1.5},
        {"max_steps": "21"},
        {"stream": True},
        {"owner_id": "SECRET"},
        {"tools": ["echo", "echo"]},
    ],
)
async def test_invalid_create_run_never_writes_input(tmp_path, overrides):
    async with api(tmp_path, lambda _: pytest.fail("Invalid input reached model")) as (client, _):
        created = await session(client)
        response = await submit(client, created["id"], body=create_body(**overrides))
        error(response, 422, "invalid_request")
        assert "SECRET" not in response.text
        assert (
            data(await client.get(f"/api/sessions/{created['id']}"))["last_message_sequence"] == 0
        )
        assert data(await client.get(f"/api/sessions/{created['id']}/runs"))["items"] == []


@pytest.mark.parametrize("key", [None, "short", "x" * 129])
async def test_create_requires_valid_idempotency_key(tmp_path, key):
    async with api(tmp_path) as (client, _):
        created = await session(client)
        headers = {} if key is None else {"Idempotency-Key": key}
        error(
            await client.post(
                f"/api/sessions/{created['id']}/runs", headers=headers, json=create_body()
            ),
            422,
            "invalid_request",
        )


async def test_sse_cursor_precedence_validation_and_terminal_204(tmp_path):
    async with api(tmp_path) as (client, _):
        created = await session(client)
        run = data(await submit(client, created["id"]), 202)
        final = await wait_terminal(client, run["id"])
        endpoint = f"/api/runs/{run['id']}/events"
        all_events = events(await client.get(endpoint))
        resumed = events(
            await client.get(
                endpoint, params={"after": "invalid"}, headers={"Last-Event-ID": f"{run['id']}:2"}
            ),
            first=3,
        )
        assert resumed == all_events[3:]
        for cursor in ["broken", "another-run:0", f"{run['id']}:-1", f"{run['id']}:1.5"]:
            error(await client.get(endpoint, params={"after": cursor}), 400, "invalid_event_cursor")
        error(
            await client.get(
                endpoint, params={"after": f"{run['id']}:{final['last_event_sequence'] + 1}"}
            ),
            409,
            "event_cursor_ahead",
        )
        complete = await client.get(
            endpoint, headers={"Last-Event-ID": f"{run['id']}:{final['last_event_sequence']}"}
        )
        assert complete.status_code == 204
        assert complete.content == b""


async def test_history_and_run_pagination_and_followup_context(tmp_path):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return model_stream({"content": "Answer"})

    async with api(tmp_path, handler) as (client, _):
        created = await session(client)
        first = data(await submit(client, created["id"]), 202)
        await wait_terminal(client, first["id"])
        second = data(
            await submit(
                client,
                created["id"],
                key="submission-0002",
                body=create_body(expected_last_message_sequence=2),
            ),
            202,
        )
        await wait_terminal(client, second["id"])
        assert [
            message["role"] for message in requests[1]["messages"] if message["role"] != "system"
        ] == [
            "user",
            "assistant",
            "user",
        ]
        assert all(set(message) <= {"role", "content"} for message in requests[1]["messages"])
        endpoint = f"/api/sessions/{created['id']}/messages"
        page = data(await client.get(endpoint, params={"limit": 2}))
        assert [item["sequence"] for item in page["items"]] == [1, 2]
        assert page["next_after_sequence"] == 2
        page2 = data(await client.get(endpoint, params={"after_sequence": 2, "before_sequence": 4}))
        assert [item["sequence"] for item in page2["items"]] == [3]
        assert page2["next_after_sequence"] is None
        run_endpoint = f"/api/sessions/{created['id']}/runs"
        runs = data(await client.get(run_endpoint, params={"limit": 1}))
        assert runs["items"][0]["id"] == second["id"]
        assert runs["next_cursor"]
        more = data(await client.get(run_endpoint, params={"cursor": runs["next_cursor"]}))
        assert [item["id"] for item in more["items"]] == [first["id"]]


class BlockingModelStream(httpx.AsyncByteStream):
    def __init__(self):
        self.entered = asyncio.Event()
        self.closed = asyncio.Event()

    async def __aiter__(self):
        chunk = {
            "id": "chat_partial",
            "choices": [{"index": 0, "delta": {"content": "Partial"}, "finish_reason": None}],
        }
        yield f"data: {json.dumps(chunk)}\n\n".encode()
        self.entered.set()
        await asyncio.Event().wait()

    async def aclose(self):
        self.closed.set()


async def test_cancel_mid_model_closes_stream_keeps_partial_and_allows_followup(tmp_path):
    blocked = BlockingModelStream()
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return httpx.Response(
                200, stream=blocked, headers={"content-type": "text/event-stream"}
            )
        return model_stream({"content": "Next answer"})

    async with api(tmp_path, handler) as (client, _):
        created = await session(client)
        run = data(await submit(client, created["id"], body=create_body(max_steps=None)), 202)
        await asyncio.wait_for(blocked.entered.wait(), 2)
        stopping = data(await client.post(f"/api/runs/{run['id']}/cancel"), 202)
        assert stopping["status"] == "cancelling"
        final = await wait_terminal(client, run["id"])
        await asyncio.wait_for(blocked.closed.wait(), 2)
        assert final["status"] == "cancelled"
        assert final["output"] is None
        assert final["error"] is None
        assert final["usage"] == {"input_tokens": None, "output_tokens": None, "total_tokens": None}
        assert (
            data(await client.post(f"/api/runs/{run['id']}/cancel"))["cancel_requested_at"]
            == stopping["cancel_requested_at"]
        )
        values = events(await client.get(f"/api/runs/{run['id']}/events"))
        types = [value["event"]["type"] for value in values]
        assert types.count("agent.cancel_requested") == 1
        assert types[-2:] == ["agent.step.cancelled", "agent.cancelled"]
        messages = data(await client.get(f"/api/sessions/{created['id']}/messages"))["items"]
        assert messages[-1]["status"] == "partial"
        assert messages[-1]["context_eligible"] is False
        assert messages[-1]["content"] == []
        assert messages[-1]["draft"]["text_blocks"] == [{"index": 0, "text": "Partial"}]
        followup = data(
            await submit(
                client,
                created["id"],
                key="submission-0002",
                body=create_body(expected_last_message_sequence=messages[-1]["sequence"]),
            ),
            202,
        )
        assert (await wait_terminal(client, followup["id"]))["status"] == "completed"
        assert [
            message["role"] for message in requests[1]["messages"] if message["role"] != "system"
        ] == ["user", "user"]
        assert "Partial" not in json.dumps(requests[1])


async def test_cancel_mid_tool_repairs_started_and_not_started_calls(tmp_path):
    entered, closed = asyncio.Event(), asyncio.Event()
    executions, requests = [], []

    async def slow_echo(arguments):
        executions.append(arguments.text)
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    registry = ToolRegistry([RegisteredTool("echo", "Blocking echo", EchoInput, slow_echo)])

    def handler(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return model_stream(
                {"tool_calls": [tool_call(call_id="call_1"), tool_call(call_id="call_2", index=1)]},
                finish="tool_calls",
            )
        return model_stream({"content": "Stopped safely"})

    async with api(tmp_path, handler, registry=registry) as (client, _):
        created = await session(client)
        run = data(await submit(client, created["id"]), 202)
        await asyncio.wait_for(entered.wait(), 2)
        data(await client.post(f"/api/runs/{run['id']}/cancel"), 202)
        final = await wait_terminal(client, run["id"])
        await asyncio.wait_for(closed.wait(), 2)
        assert final["status"] == "cancelled"
        assert final["tool_calls"] == 1
        assert executions == ["hello"]
        values = events(await client.get(f"/api/runs/{run['id']}/events"))
        interrupted = [value for value in values if value["event"]["type"] == "tool.interrupted"]
        skipped = [value for value in values if value["event"]["type"] == "tool.skipped"]
        assert [value["event"]["tool_call_id"] for value in interrupted] == ["call_1"]
        assert interrupted[0]["event"]["outcome"] == "unknown"
        assert [value["event"]["tool_call_id"] for value in skipped] == ["call_2"]
        assert not any(value["event"]["type"] == "tool.completed" for value in values)
        messages = data(await client.get(f"/api/sessions/{created['id']}/messages"))["items"]
        assert [message["role"] for message in messages] == ["user", "assistant", "tool", "tool"]
        assert [
            json.loads(message["content"][0]["content"])["code"] for message in messages[2:]
        ] == ["tool_outcome_unknown", "tool_not_started"]
        assert all(
            message["origin"] == "runtime" and message["context_eligible"]
            for message in messages[2:]
        )
        followup = data(
            await submit(
                client,
                created["id"],
                key="submission-0002",
                body=create_body(expected_last_message_sequence=4),
            ),
            202,
        )
        assert (await wait_terminal(client, followup["id"]))["status"] == "completed"
        assert [
            message["role"] for message in requests[1]["messages"] if message["role"] != "system"
        ] == [
            "user",
            "assistant",
            "tool",
            "tool",
            "user",
        ]


@pytest.mark.parametrize(
    "max_steps,expected_status,expected_steps",
    [(None, "completed", 22), (22, "completed", 22), (21, "failed", 21)],
)
async def test_persistent_runs_accept_unlimited_and_more_than_twenty_steps(
    tmp_path, max_steps, expected_status, expected_steps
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

    async with api(tmp_path, handler, default_max_steps=1) as (client, _):
        created = await session(client)
        run = data(await submit(client, created["id"], body=create_body(max_steps=max_steps)), 202)
        assert run["config"]["max_steps"] == max_steps
        final = await wait_terminal(client, run["id"])
        assert final["status"] == expected_status
        assert final["steps"] == expected_steps
        assert final["tool_calls"] == expected_steps - 1
        if expected_status == "failed":
            assert final["error"]["code"] == "step_limit_exceeded"
            messages = data(
                await client.get(f"/api/sessions/{created['id']}/messages", params={"limit": 200})
            )["items"]
            assert messages[-1]["status"] == "partial"
            assert not messages[-1]["context_eligible"]


async def test_completed_data_events_and_idempotency_survive_app_restart(tmp_path):
    model_calls = 0

    def handler(_):
        nonlocal model_calls
        model_calls += 1
        return model_stream({"content": "Persisted"})

    async with api(tmp_path, handler) as (client, _):
        created = await session(client)
        run = data(await submit(client, created["id"]), 202)
        final = await wait_terminal(client, run["id"])
        before = events(await client.get(f"/api/runs/{run['id']}/events"))
    async with api(tmp_path, handler, default_max_steps=1) as (client, _):
        assert data(await client.get(f"/api/runs/{run['id']}")) == final
        assert events(await client.get(f"/api/runs/{run['id']}/events")) == before
        replay = await submit(client, created["id"])
        assert data(replay)["config"]["max_steps"] == 8
        assert replay.headers["idempotency-replayed"] == "true"
        assert model_calls == 1


async def test_session_openapi_and_cors_contract(tmp_path):
    async with api(tmp_path) as (client, _):
        schema = (await client.get("/openapi.json")).json()
        paths = schema["paths"]
        expected = {
            "/api/sessions": ["post", "get"],
            "/api/sessions/{session_id}": ["get", "patch"],
            "/api/sessions/{session_id}/messages": ["get"],
            "/api/sessions/{session_id}/runs": ["get", "post"],
            "/api/runs/{run_id}": ["get"],
            "/api/runs/{run_id}/events": ["get"],
            "/api/runs/{run_id}/cancel": ["post"],
        }
        for path, methods in expected.items():
            for method in methods:
                assert method in paths[path]
        stream = paths["/api/runs/{run_id}/events"]["get"]["responses"]
        assert "text/event-stream" in stream["200"]["content"]
        assert "204" in stream
        response_model = paths["/api/runs/{run_id}"]["get"]["responses"]["200"]["content"][
            "application/json"
        ]["schema"]
        assert "$ref" in response_model
        response = await client.options(
            "/api/sessions",
            headers={
                "Origin": "http://localhost:5173",
                "Access-Control-Request-Method": "PATCH",
                "Access-Control-Request-Headers": "Idempotency-Key, Last-Event-ID, Content-Type",
            },
        )
        assert response.status_code == 200
        created = await client.post(
            "/api/sessions", json={}, headers={"Origin": "http://localhost:5173"}
        )
        exposed = created.headers["access-control-expose-headers"].lower()
        assert all(
            header in exposed for header in ["x-request-id", "location", "idempotency-replayed"]
        )


async def test_cancel_queued_run_never_calls_model_and_is_idempotent(tmp_path):
    blocked = BlockingModelStream()
    calls = 0

    def handler(_):
        nonlocal calls
        calls += 1
        return httpx.Response(200, stream=blocked, headers={"content-type": "text/event-stream"})

    async with api(tmp_path, handler, max_concurrent_runs=1) as (client, _):
        first_session = await session(client)
        first = data(await submit(client, first_session["id"]), 202)
        await asyncio.wait_for(blocked.entered.wait(), 2)
        second_session = await session(client)
        second = data(await submit(client, second_session["id"]), 202)
        assert data(await client.get(f"/api/runs/{second['id']}"))["status"] == "queued"
        cancelled = data(await client.post(f"/api/runs/{second['id']}/cancel"))
        assert cancelled["status"] == "cancelled"
        assert cancelled["steps"] == cancelled["tool_calls"] == 0
        assert cancelled["usage"] == {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
        assert cancelled["started_at"] is None
        assert data(await client.post(f"/api/runs/{second['id']}/cancel")) == cancelled
        values = events(await client.get(f"/api/runs/{second['id']}/events"))
        assert [value["event"]["type"] for value in values] == [
            "agent.queued",
            "message.created",
            "agent.cancel_requested",
            "agent.cancelled",
        ]
        assert values[-1]["event"]["duration_ms"] == 0
        assert calls == 1
        data(await client.post(f"/api/runs/{first['id']}/cancel"), 202)
        await wait_terminal(client, first["id"])


async def test_concurrent_identical_submissions_create_one_run(tmp_path):
    blocked = BlockingModelStream()
    async with api(
        tmp_path,
        lambda _: httpx.Response(
            200, stream=blocked, headers={"content-type": "text/event-stream"}
        ),
    ) as (client, _):
        created = await session(client)
        responses = await asyncio.gather(*(submit(client, created["id"]) for _ in range(4)))
        assert sorted(response.status_code for response in responses) == [200, 200, 200, 202]
        run_ids = {data(response, response.status_code)["id"] for response in responses}
        assert len(run_ids) == 1
        runs = data(await client.get(f"/api/sessions/{created['id']}/runs"))["items"]
        assert len(runs) == 1
        await asyncio.wait_for(blocked.entered.wait(), 2)
        data(await client.post(f"/api/runs/{runs[0]['id']}/cancel"), 202)
        await wait_terminal(client, runs[0]["id"])


async def test_subscriber_disconnect_keeps_run_alive_and_replay_complete(tmp_path):
    blocked = BlockingModelStream()
    async with api(
        tmp_path,
        lambda _: httpx.Response(
            200, stream=blocked, headers={"content-type": "text/event-stream"}
        ),
    ) as (client, app):
        created = await session(client)
        run = data(await submit(client, created["id"]), 202)
        await asyncio.wait_for(blocked.entered.wait(), 2)
        disconnected = asyncio.Event()
        sent = []
        received_request = False

        async def receive():
            nonlocal received_request
            if not received_request:
                received_request = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)
            if message["type"] == "http.response.body" and b"event: text.delta" in message.get(
                "body", b""
            ):
                disconnected.set()

        path = f"/api/runs/{run['id']}/events"
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [(b"host", b"test")],
            "server": ("test", 80),
            "client": ("test", 123),
        }
        await asyncio.wait_for(app(scope, receive, send), 2)
        assert disconnected.is_set()
        assert sent[0]["status"] == 200
        assert not blocked.closed.is_set()
        assert data(await client.get(f"/api/runs/{run['id']}"))["status"] == "running"
        data(await client.post(f"/api/runs/{run['id']}/cancel"), 202)
        await wait_terminal(client, run["id"])
        replay = events(await client.get(path))
        assert any(value["event"]["type"] == "text.delta" for value in replay)
        assert replay[-1]["event"]["type"] == "agent.cancelled"


async def test_running_execution_is_interrupted_on_shutdown_and_not_replayed_on_restart(tmp_path):
    blocked = BlockingModelStream()
    calls = 0

    def handler(_):
        nonlocal calls
        calls += 1
        return httpx.Response(200, stream=blocked, headers={"content-type": "text/event-stream"})

    async with api(tmp_path, handler) as (client, _):
        created = await session(client)
        run = data(await submit(client, created["id"]), 202)
        await asyncio.wait_for(blocked.entered.wait(), 2)
    assert blocked.closed.is_set()
    async with api(tmp_path, handler) as (client, _):
        final = data(await client.get(f"/api/runs/{run['id']}"))
        assert final["status"] == "interrupted"
        assert final["error"]["code"] == "executor_lost"
        assert final["output"] is None
        values = events(await client.get(f"/api/runs/{run['id']}/events"))
        assert values[-2]["event"]["type"] == "agent.step.interrupted"
        assert values[-1]["event"]["type"] == "agent.interrupted"
        assert calls == 1
        assert data(await client.get(f"/api/sessions/{created['id']}"))["active_run_id"] is None
        messages = data(await client.get(f"/api/sessions/{created['id']}/messages"))["items"]
        assert messages[-1]["status"] == "partial"
        assert not messages[-1]["context_eligible"]


async def test_foreign_owner_resources_are_not_exposed_by_reads_cancel_or_idempotency(tmp_path):
    async with api(tmp_path) as (client, app):
        foreign = await app.state.repository.create_session("another-owner", "Private session")
        run, created = await app.state.run_manager.submit(
            foreign["id"],
            CreateRun.model_validate(create_body()),
            "submission-0001",
            "foreign-request",
            owner="another-owner",
        )
        assert created
        assert data(await client.get("/api/sessions"))["items"] == []
        for path in [
            f"/api/sessions/{foreign['id']}",
            f"/api/sessions/{foreign['id']}/messages",
            f"/api/sessions/{foreign['id']}/runs",
        ]:
            error(
                await client.get(path, headers={"X-Owner-ID": "another-owner"}),
                404,
                "session_not_found",
            )
        error(await submit(client, foreign["id"]), 404, "session_not_found")
        error(
            await client.patch(f"/api/sessions/{foreign['id']}", json={"title": "Changed"}),
            404,
            "session_not_found",
        )
        for path in [f"/api/runs/{run['id']}", f"/api/runs/{run['id']}/events"]:
            error(await client.get(path), 404, "run_not_found")
        error(await client.post(f"/api/runs/{run['id']}/cancel"), 404, "run_not_found")


async def test_cancellation_preserves_confirmed_tool_result_before_pending_tool(tmp_path):
    entered = asyncio.Event()

    async def echo(arguments):
        if arguments.text == "first":
            return "known result"
        entered.set()
        await asyncio.Event().wait()

    registry = ToolRegistry([RegisteredTool("echo", "Echo then block", EchoInput, echo)])
    async with api(
        tmp_path,
        lambda _: model_stream(
            {
                "tool_calls": [
                    tool_call(call_id="call_1", arguments={"text": "first"}),
                    tool_call(call_id="call_2", arguments={"text": "second"}, index=1),
                ]
            },
            finish="tool_calls",
        ),
        registry=registry,
    ) as (client, _):
        created = await session(client)
        run = data(await submit(client, created["id"]), 202)
        await asyncio.wait_for(entered.wait(), 2)
        data(await client.post(f"/api/runs/{run['id']}/cancel"), 202)
        assert (await wait_terminal(client, run["id"]))["status"] == "cancelled"
        values = events(await client.get(f"/api/runs/{run['id']}/events"))
        tool_events = [
            value["event"]
            for value in values
            if value["event"]["type"] in {"tool.completed", "tool.interrupted"}
        ]
        assert [(value["type"], value["tool_call_id"]) for value in tool_events] == [
            ("tool.completed", "call_1"),
            ("tool.interrupted", "call_2"),
        ]
        messages = data(await client.get(f"/api/sessions/{created['id']}/messages"))["items"]
        assert messages[2]["origin"] == "tool"
        assert messages[2]["content"][0]["content"] == "known result"
        assert messages[2]["content"][0]["is_error"] is False
        assert messages[3]["origin"] == "runtime"


async def test_configuration_rejection_does_not_reserve_idempotency_key_or_history(tmp_path):
    async with api(tmp_path) as (client, _):
        created = await session(client)
        response = await submit(client, created["id"], body=create_body(model="missing"))
        error(response, 404, "model_not_found")
        assert (
            data(await client.get(f"/api/sessions/{created['id']}"))["last_message_sequence"] == 0
        )
        run = data(await submit(client, created["id"]), 202)
        assert (await wait_terminal(client, run["id"]))["status"] == "completed"


async def test_concurrent_distinct_keys_allow_only_one_active_run(tmp_path):
    blocked = BlockingModelStream()
    async with api(
        tmp_path,
        lambda _: httpx.Response(
            200, stream=blocked, headers={"content-type": "text/event-stream"}
        ),
    ) as (client, _):
        created = await session(client)
        responses = await asyncio.gather(
            submit(client, created["id"], key="submission-0001"),
            submit(client, created["id"], key="submission-0002"),
        )
        accepted = next(response for response in responses if response.status_code == 202)
        rejected = next(response for response in responses if response.status_code == 409)
        error(rejected, 409, "session_busy")
        run = data(accepted, 202)
        await asyncio.wait_for(blocked.entered.wait(), 2)
        assert len(data(await client.get(f"/api/sessions/{created['id']}/runs"))["items"]) == 1
        data(await client.post(f"/api/runs/{run['id']}/cancel"), 202)
        await wait_terminal(client, run["id"])


@pytest.mark.parametrize("changed", ["model_config", "tool_version"])
async def test_queued_restart_rejects_changed_execution_snapshot_before_calling_model_or_tool(
    tmp_path, changed
):
    blocked = BlockingModelStream()
    executions = []

    async def echo(arguments):
        executions.append(arguments.text)
        return arguments.text

    def registry(version):
        return ToolRegistry([RegisteredTool("echo", "Echo", EchoInput, echo, version=version)])

    async with api(
        tmp_path,
        lambda _: httpx.Response(
            200, stream=blocked, headers={"content-type": "text/event-stream"}
        ),
        registry=registry("1"),
        max_concurrent_runs=1,
    ) as (client, _):
        busy_session = await session(client)
        data(await submit(client, busy_session["id"]), 202)
        await asyncio.wait_for(blocked.entered.wait(), 2)
        queued_session = await session(client)
        queued = data(await submit(client, queued_session["id"]), 202)
        assert data(await client.get(f"/api/runs/{queued['id']}"))["status"] == "queued"

    async with api(
        tmp_path,
        lambda _: pytest.fail("A run with an unavailable snapshot must not call a model"),
        registry=registry("2" if changed == "tool_version" else "1"),
        model=model_config(model="replacement-model") if changed == "model_config" else None,
    ) as (client, _):
        final = await wait_terminal(client, queued["id"])
        assert final["status"] == "failed"
        assert final["error"]["code"] == "configuration_unavailable"
        assert final["steps"] == final["tool_calls"] == 0
        assert final["started_at"] is None
        assert final["usage"] == {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
        assert executions == []
        values = events(await client.get(f"/api/runs/{queued['id']}/events"))
        assert [value["event"]["type"] for value in values] == [
            "agent.queued",
            "message.created",
            "agent.error",
        ]
        assert (
            data(await client.get(f"/api/sessions/{queued_session['id']}"))["active_run_id"] is None
        )


@pytest.mark.parametrize(
    "finish,code", [("tool_calls", "step_limit_exceeded"), ("length", "incomplete_model_output")]
)
async def test_known_usage_survives_limit_or_finish_rejection_on_later_model_turn(
    tmp_path, finish, code
):
    calls = 0

    def handler(_):
        nonlocal calls
        calls += 1
        if calls == 1:
            return model_stream(
                {"tool_calls": [tool_call(call_id="call_1")]},
                finish="tool_calls",
                usage={"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
            )
        assert calls == 2
        delta = (
            {"tool_calls": [tool_call(call_id="call_2")]}
            if finish == "tool_calls"
            else {"content": "Truncated"}
        )
        return model_stream(
            delta,
            finish=finish,
            usage={"prompt_tokens": 7, "completion_tokens": 4, "total_tokens": 11},
        )

    async with api(tmp_path, handler) as (client, _):
        created = await session(client)
        run = data(await submit(client, created["id"], body=create_body(max_steps=2)), 202)
        final = await wait_terminal(client, run["id"])
        assert final["status"] == "failed"
        assert final["error"]["code"] == code
        assert final["steps"] == 2
        assert final["tool_calls"] == 1
        assert final["usage"] == {"input_tokens": 9, "output_tokens": 7, "total_tokens": 16}
        values = events(await client.get(f"/api/runs/{run['id']}/events"))
        assert values[-1]["event"]["usage"] == final["usage"]
        assert [
            value["event"]["tool_call_id"]
            for value in values
            if value["event"]["type"] == "tool.started"
        ] == ["call_1"]
        messages = data(await client.get(f"/api/sessions/{created['id']}/messages"))["items"]
        assert messages[-1]["status"] == "partial"
        assert messages[-1]["context_eligible"] is False
        assert messages[-1]["content"] == []


@pytest.mark.parametrize("protocol", ["anthropic_messages", "openai_responses"])
async def test_session_routes_other_model_protocols_and_persists_normalized_final_output(
    tmp_path, protocol
):
    paths = []

    def handler(request):
        paths.append(request.url.path)
        payload = json.loads(request.content)
        assert payload["model"] == "upstream-model"
        assert payload["stream"] is True
        if protocol == "anthropic_messages":
            assert payload["messages"] == [
                {"role": "user", "content": [{"type": "text", "text": "Say hello"}]}
            ]
            return sse(anthropic_stream_events())
        assert [m for m in payload["input"] if m.get("role") != "system"] == [
            {"role": "user", "content": "Say hello"}
        ]
        return sse(
            [
                {
                    "type": "response.output_item.added",
                    "output_index": 0,
                    "item": {"type": "message", "content": []},
                },
                {
                    "type": "response.content_part.added",
                    "output_index": 0,
                    "content_index": 0,
                    "part": {"type": "output_text", "text": ""},
                },
                {
                    "type": "response.output_text.delta",
                    "output_index": 0,
                    "content_index": 0,
                    "delta": "Hello",
                },
                {
                    "type": "response.completed",
                    "response": response_output(
                        message_item("Hello"),
                        usage={"input_tokens": 10, "output_tokens": 15, "total_tokens": 25},
                    ),
                },
            ]
        )

    async with api(tmp_path, handler, model=model_config(protocol=protocol)) as (client, _):
        created = await session(client)
        run = data(await submit(client, created["id"], body=create_body(tools=[])), 202)
        assert run["config"]["protocol"] == protocol
        final = await wait_terminal(client, run["id"])
        assert final["status"] == "completed"
        assert final["steps"] == 1
        assert final["tool_calls"] == 0
        assert final["output"]["message"]["content"] == [{"type": "text", "text": "Hello"}]
        assert final["usage"] == {"input_tokens": 10, "output_tokens": 15, "total_tokens": 25}
        values = events(await client.get(f"/api/runs/{run['id']}/events"))
        assert [
            value["event"]["delta"] for value in values if value["event"]["type"] == "text.delta"
        ] == ["Hello"]
        assert values[-1]["event"]["output"] == final["output"]
        assert paths == ["/v1/messages" if protocol == "anthropic_messages" else "/v1/responses"]
