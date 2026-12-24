"""Public Run contracts around isolated, persistent sandbox workspaces.

The fake replaces only the remote execution boundary; Session/Run storage, the
dispatcher, tool routing and SSE replay all use the application implementation.
"""

import asyncio
import hashlib
import json
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
import pytest
from model_helpers import model_config, model_stream, tool_call
from test_session_api import create_body, data, events, session, submit, wait_terminal

from app.config import Settings
from app.file_tools import (
    ListFilesInput,
    ReadFileInput,
    SearchTextInput,
    _list_files,
    _read_file,
    _search_text,
)
from app.main import create_app
from app.tools import ToolFailure


class FakeSandbox:
    def __init__(self):
        self.calls = []
        self.released = []
        self.entered = asyncio.Event()
        self.release_entered = asyncio.Event()
        self.release_allowed = asyncio.Event()
        self.release_allowed.set()
        self.block_execution = False
        self.fail_release = False
        self.closed = False

    def snapshot(self):
        return {"backend": "test-sandbox", "image": "test-worker"}

    async def execute(self, name, arguments, context):
        self.calls.append((name, arguments, context))
        self.entered.set()
        if self.block_execution:
            await asyncio.Event().wait()
        implementation, schema = {
            "read_file": (_read_file, ReadFileInput),
            "list_files": (_list_files, ListFilesInput),
            "search_text": (_search_text, SearchTextInput),
        }[name]
        return implementation(schema.model_validate(arguments), context)

    async def release_run(self, run_id):
        self.release_entered.set()
        await self.release_allowed.wait()
        if self.fail_release:
            raise RuntimeError("private SDK detail and credential must not be exposed")
        self.released.append(run_id)

    async def close(self):
        self.closed = True


def provider(name="read_file", arguments=None):
    arguments = arguments if arguments is not None else {"path": "note.txt"}

    def handle(request):
        messages = json.loads(request.content)["messages"]
        last_user = max(
            index for index, message in enumerate(messages) if message["role"] == "user"
        )
        results = [message for message in messages[last_user + 1 :] if message["role"] == "tool"]
        if results:
            return model_stream({"content": results[-1]["content"]})
        return model_stream(
            {
                "tool_calls": [
                    tool_call(name=name, arguments=arguments, call_id=f"call_{uuid4().hex}")
                ]
            },
            finish="tool_calls",
        )

    return handle


@asynccontextmanager
async def api(tmp_path, backend, handler=None, *, concurrency=4):
    app = create_app(
        settings=Settings(
            database_path=tmp_path / "sandbox-sessions.sqlite3",
            workspace_root=tmp_path / "workspace",
            max_concurrent_runs=concurrency,
        ),
        models=[model_config()],
        http_transport=httpx.MockTransport(handler or provider()),
        sandbox_backend=backend,
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield client, app


def directory(tmp_path, session_id):
    owner = hashlib.sha256(b"local").hexdigest()
    return (tmp_path / "workspace" / "sessions" / owner / session_id).resolve()


async def run_files(client, session_id, *, name="read_file", key=None):
    current = data(await client.get(f"/api/sessions/{session_id}"))
    run = data(
        await submit(
            client,
            session_id,
            key=key or f"sandbox-{uuid4().hex}",
            body=create_body(
                tools=[name], expected_last_message_sequence=current["last_message_sequence"]
            ),
        ),
        202,
    )
    terminal = await wait_terminal(client, run["id"])
    assert terminal["status"] == "completed", terminal
    replay = events(await client.get(f"/api/runs/{run['id']}/events"))
    return terminal, replay


async def test_two_sessions_route_to_distinct_directories_and_hide_host_paths(tmp_path):
    backend = FakeSandbox()
    async with api(tmp_path, backend) as (client, app):
        first, second = await session(client, "First"), await session(client, "Second")
        for item, text in [(first, "first private file"), (second, "second private file")]:
            root = directory(tmp_path, item["id"])
            assert root.is_dir()
            (root / "note.txt").write_text(text)
        first_run, first_events = await run_files(client, first["id"])
        second_run, second_events = await run_files(client, second["id"])
        assert len(backend.calls) == 2
        assert {call[2].workspace_root for call in backend.calls} == {
            directory(tmp_path, first["id"]),
            directory(tmp_path, second["id"]),
        }
        assert "first private file" in json.dumps(first_events)
        assert "second private file" not in json.dumps(first_events)
        assert "second private file" in json.dumps(second_events)
        assert "first private file" not in json.dumps(second_events)
        for run, replay in [(first_run, first_events), (second_run, second_events)]:
            _, snapshot = await app.state.repository.load_run(run["id"])
            assert snapshot["tool_context"]["workspace_root"] == str(
                directory(tmp_path, run["session_id"])
            )
            assert str(tmp_path) not in json.dumps(run)
            assert str(tmp_path) not in json.dumps(replay)
            assert run["id"] in backend.released


async def test_session_files_survive_new_run_backend_restart_and_archive(tmp_path):
    first_backend = FakeSandbox()
    async with api(tmp_path, first_backend) as (client, _):
        created = await session(client)
        root = directory(tmp_path, created["id"])
        (root / "note.txt").write_text("persistent original")
        _, first_events = await run_files(client, created["id"])
        assert "persistent original" in json.dumps(first_events)
        (root / "note.txt").write_text("persistent update")
        _, second_events = await run_files(client, created["id"])
        assert "persistent update" in json.dumps(second_events)
        data(await client.patch(f"/api/sessions/{created['id']}", json={"status": "archived"}))
        assert (root / "note.txt").read_text() == "persistent update"
    assert first_backend.closed
    second_backend = FakeSandbox()
    async with api(tmp_path, second_backend) as (client, _):
        data(await client.patch(f"/api/sessions/{created['id']}", json={"status": "active"}))
        _, replay = await run_files(client, created["id"])
        assert "persistent update" in json.dumps(replay)
        assert second_backend.calls[0][2].workspace_root == root


async def test_replay_reconnect_and_idempotent_retry_do_not_execute_tools_again(tmp_path):
    backend = FakeSandbox()
    async with api(tmp_path, backend) as (client, _):
        created = await session(client)
        (directory(tmp_path, created["id"]) / "note.txt").write_text("replayed file")
        terminal, replay = await run_files(client, created["id"], key="replayed-submission")
        calls, releases = len(backend.calls), len(backend.released)
        again = events(await client.get(f"/api/runs/{terminal['id']}/events"))
        assert again == replay
        cursor = replay[2]["sequence"]
        suffix = events(
            await client.get(
                f"/api/runs/{terminal['id']}/events",
                headers={"Last-Event-ID": f"{terminal['id']}:{cursor}"},
            ),
            first=cursor + 1,
        )
        assert suffix == replay[cursor + 1 :]
        retried = data(
            await submit(
                client,
                created["id"],
                key="replayed-submission",
                body=create_body(tools=["read_file"]),
            )
        )
        assert retried["id"] == terminal["id"]
        assert len(backend.calls) == calls == 1
        assert len(backend.released) == releases


@pytest.mark.parametrize("stop", [False, True])
async def test_terminal_event_waits_until_sandbox_cleanup_completes(tmp_path, stop):
    backend = FakeSandbox()
    backend.block_execution = stop
    backend.release_allowed.clear()
    async with api(tmp_path, backend) as (client, app):
        created = await session(client)
        root = directory(tmp_path, created["id"])
        (root / "note.txt").write_text("keep after stop")
        run = data(await submit(client, created["id"], body=create_body(tools=["read_file"])), 202)
        await asyncio.wait_for(backend.entered.wait(), 3)
        if stop:
            assert (
                data(await client.post(f"/api/runs/{run['id']}/cancel"), 202)["status"]
                == "cancelling"
            )
        try:
            await asyncio.wait_for(backend.release_entered.wait(), 3)
            current = data(await client.get(f"/api/runs/{run['id']}"))
            assert current["status"] == ("cancelling" if stop else "running")
            recorded = await app.state.repository.events("local", run["id"], -1)
            assert not any(
                item["event"]["type"] in {"agent.completed", "agent.cancelled"} for item in recorded
            )
        finally:
            backend.release_allowed.set()
        terminal = await wait_terminal(client, run["id"])
        assert terminal["status"] == ("cancelled" if stop else "completed")
        assert run["id"] in backend.released
        assert (root / "note.txt").read_text() == "keep after stop"


async def test_unconfirmed_cleanup_is_interrupted_and_does_not_claim_stopped(tmp_path):
    backend = FakeSandbox()
    backend.block_execution = True
    backend.fail_release = True
    async with api(tmp_path, backend) as (client, _):
        created = await session(client)
        run = data(await submit(client, created["id"], body=create_body(tools=["read_file"])), 202)
        await asyncio.wait_for(backend.entered.wait(), 3)
        data(await client.post(f"/api/runs/{run['id']}/cancel"), 202)
        terminal = await wait_terminal(client, run["id"])
        assert terminal["status"] == "interrupted"
        assert terminal["error"]["code"] == "sandbox_cleanup_failed"
        replay = events(await client.get(f"/api/runs/{run['id']}/events"))
        assert replay[-1]["event"]["type"] == "agent.interrupted"
        assert "private SDK detail" not in json.dumps(replay)


async def test_old_shared_root_files_are_not_inherited_by_new_session(tmp_path):
    backend = FakeSandbox()
    async with api(tmp_path, backend) as (client, _):
        (tmp_path / "workspace" / "note.txt").write_text("old shared private contents")
        created = await session(client)
        _, replay = await run_files(client, created["id"])
        assert "file_not_found" in json.dumps(replay)
        assert "old shared private contents" not in json.dumps(replay)
        assert (tmp_path / "workspace" / "note.txt").exists()


async def test_sandbox_outage_never_falls_back_to_reading_host_files(tmp_path):
    class UnavailableSandbox(FakeSandbox):
        async def execute(self, name, arguments, context):
            self.calls.append((name, arguments, context))
            raise ToolFailure("sandbox_unavailable", "The sandbox service is unavailable.", True)

    backend = UnavailableSandbox()
    async with api(tmp_path, backend) as (client, _):
        created = await session(client)
        (directory(tmp_path, created["id"]) / "note.txt").write_text("host file must not leak")
        _, replay = await run_files(client, created["id"])
        assert len(backend.calls) == 1
        assert "sandbox_unavailable" in json.dumps(replay)
        assert "host file must not leak" not in json.dumps(replay)


async def test_tool_cleanup_failure_halts_batch_and_model_even_when_final_cleanup_succeeds(
    tmp_path,
):
    class CleanupFailedSandbox(FakeSandbox):
        async def execute(self, name, arguments, context):
            self.calls.append((name, arguments, context))
            raise ToolFailure(
                "sandbox_cleanup_failed", "Sandbox termination could not be confirmed.", True
            )

    model_requests = []

    def model(request):
        model_requests.append(request)
        return model_stream(
            {
                "tool_calls": [
                    tool_call("read_file", {"path": "note.txt"}, call_id="failed_cleanup"),
                    tool_call("list_files", {}, call_id="must_not_execute", index=1),
                ]
            },
            finish="tool_calls",
        )

    backend = CleanupFailedSandbox()
    async with api(tmp_path, backend, model) as (client, _):
        created = await session(client)
        run = data(
            await submit(
                client,
                created["id"],
                body=create_body(tools=["read_file", "list_files"]),
            ),
            202,
        )
        terminal = await wait_terminal(client, run["id"])
        assert terminal["status"] == "interrupted"
        assert terminal["error"]["code"] == "sandbox_cleanup_failed"
        assert len(model_requests) == 1
        assert len(backend.calls) == 1 and backend.calls[0][0] == "read_file"
        assert run["id"] in backend.released
        replay = events(await client.get(f"/api/runs/{run['id']}/events"))
        completed = [item["event"] for item in replay if item["event"]["type"] == "tool.completed"]
        assert len(completed) == 1
        assert completed[0]["tool_call_id"] == "failed_cleanup"
        assert completed[0]["status"] == "error"
        assert completed[0]["error"]["code"] == "sandbox_cleanup_failed"
        started = [item["event"] for item in replay if item["event"]["type"] == "tool.started"]
        assert [event["tool_call_id"] for event in started] == ["failed_cleanup"]
        assert replay[-1]["event"]["type"] == "agent.interrupted"


async def test_queued_run_rejects_changed_sandbox_snapshot_before_model_or_tool_execution(tmp_path):
    backend = FakeSandbox()
    entered, release = asyncio.Event(), asyncio.Event()
    model_requests = []

    async def model(request):
        model_requests.append(request)
        entered.set()
        await release.wait()
        return model_stream({"content": "Finished existing run"})

    async with api(tmp_path, backend, model, concurrency=1) as (client, _):
        busy_session = await session(client)
        busy_run = data(await submit(client, busy_session["id"], body=create_body(tools=[])), 202)
        await asyncio.wait_for(entered.wait(), 3)
        queued_session = await session(client)
        queued_run = data(
            await submit(client, queued_session["id"], body=create_body(tools=["read_file"])),
            202,
        )
        assert data(await client.get(f"/api/runs/{queued_run['id']}"))["status"] == "queued"
        backend.snapshot = lambda: {"backend": "test-sandbox", "image": "changed-worker"}
        release.set()
        assert (await wait_terminal(client, busy_run["id"]))["status"] == "completed"
        terminal = await wait_terminal(client, queued_run["id"])
        assert terminal["status"] == "failed"
        assert terminal["error"]["code"] == "configuration_unavailable"
        assert len(model_requests) == 1
        assert backend.calls == []


@pytest.mark.parametrize(
    "name,arguments,expected",
    [
        ("list_files", {}, "note.txt"),
        ("read_file", {"path": "note.txt"}, "three tools routed"),
        ("search_text", {"query": "routed"}, "three tools routed"),
    ],
)
async def test_each_file_tool_routes_through_sandbox_backend(tmp_path, name, arguments, expected):
    backend = FakeSandbox()
    async with api(tmp_path, backend, provider(name, arguments)) as (client, _):
        created = await session(client)
        (directory(tmp_path, created["id"]) / "note.txt").write_text("three tools routed")
        _, replay = await run_files(client, created["id"], name=name)
        assert len(backend.calls) == 1 and backend.calls[0][0] == name
        assert expected in json.dumps(replay)
