"""Run-owned file-tool context, workspace snapshots, cancellation and replay."""

import asyncio
import json
import sqlite3
import threading
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from model_helpers import model_config, model_stream, tool_call
from pydantic import ValidationError
from test_session_api import (
    BlockingModelStream,
    create_body,
    data,
    events,
    session,
    submit,
    wait_terminal,
)

from app.config import Settings
from app.main import create_app
from app.tools import EchoInput, RegisteredTool, ToolOutput, ToolRegistry
from app.workspaces import SessionWorkspaces


class InProcessTestSandbox:
    """Explicit test double; production never falls back to host execution."""

    def snapshot(self):
        return {"backend": "test"}

    async def execute(self, name, arguments, context):
        from app.file_tools import file_tools

        tool = next(tool for tool in file_tools() if tool.name == name)
        return await tool.handler(tool.input_model.model_validate(arguments), context)

    async def release_run(self, run_id):
        pass

    async def close(self):
        pass


@asynccontextmanager
async def api(tmp_path, handler=None, *, workspace=None, registry=None, concurrency=4):
    app = create_app(
        settings=Settings(
            database_path=tmp_path / "context.sqlite3",
            workspace_root=workspace if workspace is not None else tmp_path / "workspace",
            max_concurrent_runs=concurrency,
        ),
        models=[model_config()],
        http_transport=httpx.MockTransport(
            handler or (lambda _: model_stream({"content": "Done"}))
        ),
        tool_registry=registry,
        sandbox_backend=InProcessTestSandbox(),
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield client, app


def contextual_registry(contexts):
    async def echo(arguments):
        return arguments.text

    async def inspect_context(arguments, context):
        contexts.append(context)
        return ToolOutput(data={"text": arguments.text}, truncated=False)

    return ToolRegistry(
        [
            RegisteredTool("echo", "Echo", EchoInput, echo),
            RegisteredTool(
                "inspect_context",
                "Inspect trusted context",
                EchoInput,
                inspect_context,
                requires_context=True,
            ),
        ]
    )


def test_workspace_configuration_default_and_environment(monkeypatch, tmp_path):
    monkeypatch.delenv("R_AGENT_WORKSPACE_ROOT")
    assert Settings().workspace_root == Path("workspace")
    monkeypatch.setenv("R_AGENT_WORKSPACE_ROOT", str(tmp_path / "chosen"))
    assert Settings().workspace_root == tmp_path / "chosen"


@pytest.mark.parametrize("value", ["", " ", "\x00bad"])
def test_empty_or_invalid_workspace_configuration_rejected(value):
    with pytest.raises(ValidationError):
        Settings(workspace_root=value)


async def test_startup_creates_and_resolves_relative_workspace_once(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    async with api(tmp_path, workspace=Path("nested/workspace")) as (_, app):
        expected = (tmp_path / "nested/workspace").resolve()
        assert expected.is_dir()
        assert app.state.workspace_root == expected
        assert app.state.run_manager.workspace_root == expected
        monkeypatch.chdir(tmp_path.parent)
        assert app.state.run_manager.workspace_root == expected


async def test_startup_rejects_existing_file_as_workspace(tmp_path):
    path = tmp_path / "not-a-directory"
    path.write_text("existing data")
    with pytest.raises((OSError, ValueError)):
        async with api(tmp_path, workspace=path):
            pytest.fail("Startup accepted a regular file workspace")
    assert path.read_text() == "existing data"


async def test_each_call_receives_trusted_distinct_context_and_private_workspace_snapshot(tmp_path):
    contexts = []

    def provider(request):
        payload = json.loads(request.content)
        if any(message["role"] == "tool" for message in payload["messages"]):
            return model_stream({"content": "Done"})
        return model_stream(
            {"tool_calls": [tool_call(name="inspect_context")]}, finish="tool_calls"
        )

    async with api(tmp_path, provider, registry=contextual_registry(contexts)) as (client, app):
        sessions = [await session(client), await session(client)]
        runs = [
            data(await submit(client, item["id"], body=create_body(tools=["inspect_context"])), 202)
            for item in sessions
        ]
        for run in runs:
            assert (await wait_terminal(client, run["id"]))["status"] == "completed"
            _, snapshot = await app.state.repository.load_run(run["id"])
            expected = app.state.workspaces.path_for("local", run["session_id"])
            assert snapshot["tool_context"] == {"workspace_root": str(expected)}
            assert snapshot["owner_id"] == "local"
            assert "tool_context" not in run["config"]
            assert str(app.state.workspace_root) not in json.dumps(run)
        assert len(contexts) == 2 and contexts[0] is not contexts[1]
        by_run = {context.run_id: context for context in contexts}
        for run in runs:
            context = by_run[run["id"]]
            assert context.session_id == run["session_id"]
            assert context.owner_id == "local"
            assert context.tool_call_id == "call_1"
            assert context.workspace_root == app.state.workspaces.path_for(
                "local", run["session_id"]
            )
        contexts[0].cancel()
        contexts[1].check_cancelled()


async def test_active_run_keeps_snapshotted_workspace_when_manager_configuration_changes(tmp_path):
    contexts = []
    entered, release = asyncio.Event(), asyncio.Event()
    requests = []

    async def provider(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            entered.set()
            await release.wait()
            return model_stream(
                {"tool_calls": [tool_call(name="inspect_context")]}, finish="tool_calls"
            )
        return model_stream({"content": "Done"})

    async with api(tmp_path, provider, registry=contextual_registry(contexts)) as (client, app):
        created = await session(client)
        run = data(
            await submit(client, created["id"], body=create_body(tools=["inspect_context"])), 202
        )
        await asyncio.wait_for(entered.wait(), 2)
        original_root = app.state.workspaces.path_for("local", created["id"])
        app.state.run_manager.workspace_root = (tmp_path / "changed-during-run").resolve()
        release.set()
        final = await wait_terminal(client, run["id"])
        assert final["status"] == "completed", final["error"]
        assert len(contexts) == 1 and contexts[0].workspace_root == original_root


@pytest.mark.parametrize(
    "field", ["workspace_root", "owner_id", "session_id", "run_id", "tool_call_id"]
)
async def test_model_cannot_forge_context_as_tool_arguments(tmp_path, field):
    contexts = []
    arguments = {"text": "hello", field: "forged-context-value"}

    def provider(_):
        return model_stream(
            {"tool_calls": [tool_call(name="inspect_context", arguments=arguments)]},
            finish="tool_calls",
        )

    async with api(tmp_path, provider, registry=contextual_registry(contexts)) as (client, _):
        created = await session(client)
        run = data(
            await submit(client, created["id"], body=create_body(tools=["inspect_context"])), 202
        )
        final = await wait_terminal(client, run["id"])
        assert final["status"] == "failed"
        assert final["error"]["code"] == "invalid_tool_arguments"
        assert contexts == []
        replay = events(await client.get(f"/api/runs/{run['id']}/events"))
        assert not any(event["event"]["type"] == "tool.started" for event in replay)
        assert "forged-context-value" not in json.dumps(final["error"])


@pytest.mark.parametrize("field", ["workspace_root", "tool_context"])
async def test_api_request_cannot_supply_execution_workspace(tmp_path, field):
    async with api(tmp_path, lambda _: pytest.fail("Invalid request called the model")) as (
        client,
        _,
    ):
        created = await session(client)
        response = await submit(
            client, created["id"], body=create_body(**{field: {"workspace_root": "/outside"}})
        )
        assert response.status_code == 422, response.text
        assert data(await client.get(f"/api/sessions/{created['id']}/runs"))["items"] == []


@pytest.mark.parametrize("requires_context", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("changed", [False, True])
async def test_queued_restart_requires_matching_workspace_and_legacy_context_compatibility(
    tmp_path, requires_context, legacy, changed
):
    contexts = []
    blocked = BlockingModelStream()
    workspace = tmp_path / "initial-workspace"
    selected = "inspect_context" if requires_context else "echo"
    async with api(
        tmp_path,
        lambda _: httpx.Response(
            200, stream=blocked, headers={"content-type": "text/event-stream"}
        ),
        workspace=workspace,
        registry=contextual_registry(contexts),
        concurrency=1,
    ) as (client, _):
        busy = await session(client)
        data(await submit(client, busy["id"]), 202)
        await asyncio.wait_for(blocked.entered.wait(), 2)
        queued_session = await session(client)
        queued = data(
            await submit(client, queued_session["id"], body=create_body(tools=[selected])), 202
        )
        assert data(await client.get(f"/api/runs/{queued['id']}"))["status"] == "queued"
    if legacy:
        with sqlite3.connect(tmp_path / "context.sqlite3") as database:
            snapshot = json.loads(
                database.execute(
                    "SELECT data FROM run_snapshots WHERE run_id=?", (queued["id"],)
                ).fetchone()[0]
            )
            snapshot.pop("tool_context")
            database.execute(
                "UPDATE run_snapshots SET data=? WHERE run_id=?",
                (json.dumps(snapshot), queued["id"]),
            )
    requests = []

    def provider(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return model_stream({"tool_calls": [tool_call(name=selected)]}, finish="tool_calls")
        return model_stream({"content": "Done"})

    expected_failure = requires_context if legacy else changed
    async with api(
        tmp_path,
        provider,
        workspace=tmp_path / "changed-workspace" if changed else workspace,
        registry=contextual_registry(contexts),
    ) as (client, _):
        final = await wait_terminal(client, queued["id"])
        if expected_failure:
            assert final["status"] == "failed"
            assert final["error"]["code"] == "configuration_unavailable"
            assert requests == contexts == []
            assert final["steps"] == final["tool_calls"] == 0
        else:
            assert final["status"] == "completed", final["error"]
            assert len(requests) == 2
            if requires_context:
                assert contexts[0].workspace_root == SessionWorkspaces(
                    workspace.resolve()
                ).path_for("local", queued_session["id"])


async def test_file_list_read_search_results_are_structured_truncated_and_replayed_once(
    tmp_path, monkeypatch
):
    from app import file_tools

    executions = {name: 0 for name in ("list_files", "read_file", "search_text")}
    for name in executions:
        original = getattr(file_tools, f"_{name}")

        def counted(arguments, context, name=name, original=original):
            executions[name] += 1
            return original(arguments, context)

        monkeypatch.setattr(file_tools, f"_{name}", counted)
    requests = []
    turns = [
        ("list_files", {"path": ".", "limit": 1}),
        ("read_file", {"path": "notes.txt", "max_bytes": 5}),
        ("search_text", {"query": "needle", "limit": 1}),
    ]

    def provider(request):
        requests.append(json.loads(request.content))
        if len(requests) <= len(turns):
            name, arguments = turns[len(requests) - 1]
            return model_stream(
                {
                    "tool_calls": [
                        tool_call(name=name, arguments=arguments, call_id=f"call_{len(requests)}")
                    ]
                },
                finish="tool_calls",
            )
        return model_stream({"content": "Files inspected"})

    async with api(tmp_path, provider) as (client, app):
        tools = (await client.get("/api/tools")).json()["data"]
        for tool in tools:
            if tool["name"] in {name for name, _ in turns}:
                assert "workspace_root" not in tool["parameters"]["properties"]
                assert "owner_id" not in tool["parameters"]["properties"]
        created = await session(client)
        root = app.state.workspaces.path_for("local", created["id"])
        (root / "notes.txt").write_text("needle one\nneedle two\n", encoding="utf-8")
        (root / "nested").mkdir()
        (root / "nested/code.py").write_text("needle three\n", encoding="utf-8")
        run = data(
            await submit(
                client, created["id"], body=create_body(tools=[name for name, _ in turns])
            ),
            202,
        )
        final = await wait_terminal(client, run["id"])
        assert final["status"] == "completed", final["error"]
        assert final["steps"] == 4 and final["tool_calls"] == 3
        replay = events(await client.get(f"/api/runs/{run['id']}/events"))
        completed = [item for item in replay if item["event"]["type"] == "tool.completed"]
        assert [item["event"]["name"] for item in completed] == [name for name, _ in turns]
        results = [json.loads(item["event"]["result"]["content"]) for item in completed]
        assert all(result["ok"] is True and result["truncated"] is True for result in results)
        assert len(results[0]["data"]["entries"]) == 1
        assert results[1]["data"]["content"] == "needl"
        assert results[1]["data"]["next_offset"] == 5
        assert len(results[2]["data"]["matches"]) == 1
        assert all(item["event"]["status"] == "success" for item in completed)
        assert str(app.state.workspace_root) not in json.dumps(results)
        first = completed[0]["sequence"]
        resumed = events(
            await client.get(
                f"/api/runs/{run['id']}/events", params={"after": f"{run['id']}:{first}"}
            ),
            first=first + 1,
        )
        assert resumed == replay[first + 1 :]
        assert events(await client.get(f"/api/runs/{run['id']}/events")) == replay
        assert len(requests) == 4
        assert executions == {"list_files": 1, "read_file": 1, "search_text": 1}


@pytest.mark.parametrize(
    "name,arguments",
    [
        ("list_files", {"path": "../outside"}),
        ("read_file", {"path": "missing.txt"}),
        ("search_text", {"query": "needle", "path": "../outside"}),
    ],
)
async def test_file_error_is_structured_and_returned_to_model_with_tool_sse(
    tmp_path, name, arguments
):
    requests = []

    def provider(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return model_stream(
                {"tool_calls": [tool_call(name=name, arguments=arguments)]}, finish="tool_calls"
            )
        return model_stream({"content": "Recovered from unavailable file"})

    async with api(tmp_path, provider) as (client, app):
        created = await session(client)
        run = data(await submit(client, created["id"], body=create_body(tools=[name])), 202)
        assert (await wait_terminal(client, run["id"]))["status"] == "completed"
        replay = events(await client.get(f"/api/runs/{run['id']}/events"))
        completed = next(
            item["event"] for item in replay if item["event"]["type"] == "tool.completed"
        )
        result = json.loads(completed["result"]["content"])
        assert completed["status"] == "error" and completed["result"]["is_error"] is True
        assert result["ok"] is False and result["truncated"] is False
        assert result["error"]["code"] == completed["error"]["code"]
        assert isinstance(result["error"]["retryable"], bool)
        assert str(app.state.workspace_root) not in json.dumps(result)
        model_result = json.loads(requests[-1]["messages"][-1]["content"])
        assert model_result["is_error"] is True
        assert json.loads(json.loads(model_result["content"])["content"]) == result


async def test_stopping_scan_cancels_worker_and_emits_interrupted_tool_without_reexecution(
    tmp_path, monkeypatch
):
    from app import file_tools

    entered, exited = threading.Event(), threading.Event()
    contexts = []

    def blocked_scan(arguments, context):
        contexts.append(context)
        entered.set()
        try:
            while not exited.wait(0.005):
                context.check_cancelled()
        finally:
            exited.set()

    monkeypatch.setattr(file_tools, "_search_text", blocked_scan)

    def provider(_):
        return model_stream(
            {"tool_calls": [tool_call(name="search_text", arguments={"query": "needle"})]},
            finish="tool_calls",
        )

    async with api(tmp_path, provider) as (client, _):
        created = await session(client)
        run = data(
            await submit(client, created["id"], body=create_body(tools=["search_text"])), 202
        )
        assert await asyncio.to_thread(entered.wait, 2)
        data(await client.post(f"/api/runs/{run['id']}/cancel"), 202)
        assert (await wait_terminal(client, run["id"]))["status"] == "cancelled"
        assert exited.is_set()
        assert len(contexts) == 1
        replay = events(await client.get(f"/api/runs/{run['id']}/events"))
        kinds = [item["event"]["type"] for item in replay]
        assert "tool.started" in kinds and "tool.interrupted" in kinds
        assert "tool.completed" not in kinds and kinds[-1] == "agent.cancelled"
        assert events(await client.get(f"/api/runs/{run['id']}/events")) == replay
        assert len(contexts) == 1
