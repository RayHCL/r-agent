"""Public Run failure/replay/cancellation contracts for untrusted computations."""

import asyncio

import httpx
import pytest
from model_helpers import model_stream, tool_call
from test_external_tools import external
from test_session_api import api, create_body, data, events, session, submit, wait_terminal
from test_transport import ByteStream

from app import tools
from app.tools import ToolRegistry


@pytest.mark.parametrize("cancel", [False, True])
async def test_schema_validation_keeps_health_and_cancel_responsive(tmp_path, monkeypatch, cancel):
    monkeypatch.setattr(tools, "VALIDATION_TIMEOUT_SECONDS", 0.8)
    schema = {
        "type": "object",
        "properties": {
            "value": {
                "type": "string",
                "pattern": "^(a+)+$",
            }
        },
    }
    registry = ToolRegistry([external(parameters=schema)])
    spawned = asyncio.Event()
    processes = []
    original = asyncio.create_subprocess_exec

    async def track(*args, **kwargs):
        process = await original(*args, **kwargs)
        processes.append(process)
        spawned.set()
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", track)
    provider = lambda _: model_stream(  # noqa: E731
        {"tool_calls": [tool_call("remote", {"value": "a" * 28 + "!"}, call_id="call_1")]},
        finish="tool_calls",
    )
    async with api(tmp_path, provider, registry=registry) as (client, _):
        conversation = await session(client)
        run = data(
            await submit(client, conversation["id"], body=create_body(tools=["remote"])), 202
        )
        await asyncio.wait_for(spawned.wait(), 2)
        await asyncio.sleep(0.1)
        assert (await asyncio.wait_for(client.get("/health"), 0.5)).status_code == 200
        if cancel:
            await asyncio.wait_for(client.post(f"/api/runs/{run['id']}/cancel"), 0.5)
        final = await wait_terminal(client, run["id"])
        assert final["status"] == ("cancelled" if cancel else "failed")
        if not cancel:
            assert final["error"]["code"] == "tool_validation_timeout"
        assert not data(await client.get(f"/api/sessions/{conversation['id']}"))["active_run_id"]
        assert processes and all(p.returncode is not None for p in processes)


@pytest.mark.parametrize("limit", ["size", "events", "time"])
async def test_upstream_limits_fail_runs_replay_and_release_session(tmp_path, limit):
    frame = model_stream({"content": "x" * 256}).content.split(b"\n\n")[0] + b"\n\n"

    class SlowStream(ByteStream):
        async def __aiter__(self):
            while True:
                await asyncio.sleep(0.005)
                yield frame

    source = SlowStream([]) if limit == "time" else ByteStream([frame] * 10)
    calls = 0

    def provider(_):
        nonlocal calls
        calls += 1
        if calls > 1:
            return model_stream({"content": "Recovered"})
        return httpx.Response(200, stream=source, headers={"content-type": "text/event-stream"})

    codes = {
        "size": "upstream_response_too_large",
        "events": "upstream_event_limit",
        "time": "upstream_timeout",
    }
    async with api(tmp_path, provider) as (client, app):
        transport = app.state.service.transport
        if limit == "size":
            transport.max_response_bytes = 1024
        elif limit == "events":
            transport.max_events = 2
        else:
            transport.step_timeout_seconds = 0.05
        conversation = await session(client)
        run = data(await submit(client, conversation["id"], body=create_body(tools=[])), 202)
        final = await wait_terminal(client, run["id"])
        assert final["status"] == "failed" and final["error"]["code"] == codes[limit]
        replay = events(await client.get(f"/api/runs/{run['id']}/events"))
        assert replay[-1]["event"]["error"]["code"] == codes[limit]
        assert source.closed
        current = data(await client.get(f"/api/sessions/{conversation['id']}"))
        assert current["active_run_id"] is None
        transport.max_events = 200_000
        transport.step_timeout_seconds = 600
        next_run = data(
            await submit(
                client,
                conversation["id"],
                key="next-submission",
                body=create_body(
                    tools=[], expected_last_message_sequence=current["last_message_sequence"]
                ),
            ),
            202,
        )
        assert (await wait_terminal(client, next_run["id"]))["status"] == "completed"
