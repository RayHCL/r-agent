"""The complete Agent path uses the shipped MCP subprocess, with only the model mocked."""

import json
import sys
from pathlib import Path

import httpx
from model_helpers import model_config, model_stream, tool_call
from test_prompt_security import approve_next
from test_session_api import create_body, data, events, session, submit, wait_terminal

from app.config import Settings
from app.main import create_app


async def test_demo_tool_is_discovered_selected_executed_and_returned_to_the_model(tmp_path):
    alias = ""
    calls = []

    def provider(request):
        payload = json.loads(request.content)
        calls.append(payload)
        assert [tool["function"]["name"] for tool in payload["tools"]] == [alias]
        if len(calls) == 1:
            return model_stream(
                {"tool_calls": [tool_call(name=alias, arguments={"a": 2, "b": 3})]},
                finish="tool_calls",
            )
        results = [message for message in payload["messages"] if message["role"] == "tool"]
        assert len(results) == 1
        assert (
            json.loads(json.loads(results[0]["content"])["content"])["structuredContent"]["sum"]
            == 5
        )
        return model_stream({"content": "2 + 3 = 5"})

    app = create_app(
        settings=Settings(database_path=tmp_path / "demo.sqlite3"),
        models=[model_config()],
        http_transport=httpx.MockTransport(provider),
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            saved = data(
                await client.post(
                    "/api/mcp-servers",
                    json={
                        "id": "demo",
                        "name": "Local example",
                        "transport": "stdio",
                        "command": sys.executable,
                        "args": [str(Path(__file__).parents[1] / "examples" / "mcp_demo.py")],
                        "enabled": True,
                    },
                ),
                201,
            )
            alias = next(tool["name"] for tool in saved["tools"] if tool["remote_name"] == "add")
            conversation = await session(client)
            run = data(
                await submit(client, conversation["id"], body=create_body(tools=[alias])), 202
            )
            await approve_next(client, run["id"])
            final = await wait_terminal(client, run["id"])
            assert final["status"] == "completed", final
            assert final["output"]["message"]["content"][0]["text"] == "2 + 3 = 5"
            assert final["tool_calls"] == 1 and final["steps"] == 2
            replay = events(await client.get(f"/api/runs/{run['id']}/events"))
            started = [item["event"] for item in replay if item["event"]["type"] == "tool.started"]
            completed = [
                item["event"] for item in replay if item["event"]["type"] == "tool.completed"
            ]
            assert len(started) == len(completed) == 1
            assert started[0]["name"] == alias and completed[0]["status"] == "success"
            assert json.loads(completed[0]["result"]["content"])["structuredContent"]["sum"] == 5
            assert replay[-1]["event"]["type"] == "agent.completed"
            assert len(calls) == 2
