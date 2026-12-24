"""Opt-in end-to-end checks against the local OpenSandbox Docker service.

Run from backend/: R_AGENT_TEST_OPENSANDBOX=1 uv run pytest tests/test_opensandbox_live.py
Requires sandbox/README.md setup. Only the model response is mocked; sandbox
creation, command execution, read-only mounts, deletion and persistence are real.
"""

import asyncio
import json
import os
import shlex
import shutil
import tomllib
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from document_helpers import pdf_bytes, pptx_bytes, xlsx_bytes
from model_helpers import model_config, model_stream, tool_call
from opensandbox.exceptions import SandboxApiException
from opensandbox.manager import SandboxManager
from opensandbox.models.execd import ExecutionHandlers, RunCommandOpts
from opensandbox.sandbox import Sandbox
from pydantic import SecretStr
from test_docx_reader import docx_bytes, paragraph
from test_session_api import TERMINAL, create_body, data, events, session, submit

from app.config import Settings
from app.main import create_app
from app.sandbox_backend import OpenSandboxBackend
from app.workspaces import SessionWorkspaces

pytestmark = pytest.mark.skipif(
    os.environ.get("R_AGENT_TEST_OPENSANDBOX") != "1",
    reason="Set R_AGENT_TEST_OPENSANDBOX=1 after configuring the local Docker sandbox service",
)


@pytest.fixture
def live_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1,::1")
    monkeypatch.setenv("no_proxy", "localhost,127.0.0.1,::1")
    config_path = Path.cwd() / "data" / "opensandbox.toml"
    if not config_path.is_file():
        pytest.fail("Run from backend/ after configuring data/opensandbox.toml")
    with config_path.open("rb") as stream:
        server = tomllib.load(stream)["server"]
    # The Docker server allows the workspace tree; /tmp is deliberately not used
    # for bind mounts. The database and model configuration remain outside it.
    workspace = (Path.cwd() / "workspace" / f"qa-live-{uuid4().hex}").resolve()
    workspace.mkdir(parents=True)
    try:
        yield Settings(
            database_path=tmp_path / "live.sqlite3",
            workspace_root=workspace,
            opensandbox_url=f"http://127.0.0.1:{server.get('port', 8080)}",
            opensandbox_api_key=SecretStr(server["api_key"]),
            opensandbox_image="r-agent-tools:latest",
            opensandbox_request_timeout_seconds=15,
            opensandbox_ready_timeout_seconds=30,
            opensandbox_tool_timeout_seconds=20,
            opensandbox_timeout_seconds=300,
        )
    finally:
        # This fixture owns exactly this newly-created directory, never the
        # application's workspace root or any existing user session.
        shutil.rmtree(workspace)


class ObservedSandbox(OpenSandboxBackend):
    """Observe real resources without substituting any sandbox behavior."""

    def __init__(self, settings):
        self.created: dict[str, list[str]] = {}
        self.commands: list[tuple[str, str]] = []
        self.confirmed_deleted: set[str] = set()

        async def create(image, **kwargs):
            sandbox = await Sandbox.create(image, **kwargs)
            run_id = kwargs["metadata"]["r-agent-run"]
            self.created.setdefault(run_id, []).append(sandbox.id)
            return sandbox

        super().__init__(settings, sandbox_factory=create)

    async def _command(self, sandbox, name, arguments):
        self.commands.append((sandbox.id, name))
        return await super()._command(sandbox, name, arguments)

    async def release_run(self, run_id):
        await super().release_run(run_id)
        if run_id not in self.created:
            return
        # This runs before RunManager can commit the terminal event. A live
        # control-plane GET must return 404, not merely a local handle removal.
        async with await SandboxManager.create(connection_config=self._connection()) as manager:
            for sandbox_id in self.created[run_id]:
                with pytest.raises(SandboxApiException) as failure:
                    await manager.get_sandbox_info(sandbox_id)
                assert failure.value.status_code == 404
        self.confirmed_deleted.add(run_id)


@asynccontextmanager
async def api(settings, sandbox, model):
    app = create_app(
        settings=settings,
        models=[model_config()],
        http_transport=httpx.MockTransport(model),
        sandbox_backend=sandbox,
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield client, app


async def wait_terminal(client, run_id):
    async with asyncio.timeout(60):
        while True:
            run = data(await client.get(f"/api/runs/{run_id}"))
            if run["status"] in TERMINAL:
                return run
            await asyncio.sleep(0.05)


def file_model(request):
    messages = json.loads(request.content)["messages"]
    last_user = max(index for index, item in enumerate(messages) if item["role"] == "user")
    results = [item for item in messages[last_user + 1 :] if item["role"] == "tool"]
    if results:
        return model_stream({"content": "\n".join(item["content"] for item in results)})
    calls = [
        ("list_files", {}),
        ("read_file", {"path": "note.txt"}),
        ("search_text", {"query": "marker"}),
    ]
    return model_stream(
        {
            "tool_calls": [
                tool_call(name, arguments, call_id=f"call_{uuid4().hex}", index=index)
                for index, (name, arguments) in enumerate(calls)
            ]
        },
        finish="tool_calls",
    )


async def submit_files(client, session_id):
    current = data(await client.get(f"/api/sessions/{session_id}"))
    return data(
        await submit(
            client,
            session_id,
            key=f"live-{uuid4().hex}",
            body=create_body(
                tools=["list_files", "read_file", "search_text"],
                expected_last_message_sequence=current["last_message_sequence"],
            ),
        ),
        202,
    )


async def completed_files(client, sandbox, session_id, expected_text):
    run = await submit_files(client, session_id)
    terminal = await wait_terminal(client, run["id"])
    assert terminal["status"] == "completed", terminal["error"]
    assert run["id"] in sandbox.confirmed_deleted
    replay = events(await client.get(f"/api/runs/{run['id']}/events"))
    completed = [item["event"] for item in replay if item["event"]["type"] == "tool.completed"]
    assert [item["name"] for item in completed] == ["list_files", "read_file", "search_text"]
    assert all(item["status"] == "success" for item in completed), completed
    payloads = {item["name"]: json.loads(item["result"]["content"]) for item in completed}
    assert payloads["read_file"]["data"]["content"] == expected_text
    assert payloads["search_text"]["data"]["matches"][0]["text"] == expected_text
    assert payloads["list_files"]["data"]["entries"][0]["path"] == "note.txt"
    assert len(sandbox.created[run["id"]]) == 1
    return terminal, replay


async def test_live_sessions_persist_and_sse_replay_never_reexecutes(live_settings):
    sandbox = ObservedSandbox(live_settings)
    workspaces = SessionWorkspaces(live_settings.workspace_root)
    async with api(live_settings, sandbox, file_model) as (client, _):
        first, second = await session(client, "Live A"), await session(client, "Live B")
        first_root = workspaces.path_for("local", first["id"])
        second_root = workspaces.path_for("local", second["id"])
        assert first_root != second_root
        (first_root / "note.txt").write_text("marker session-A", encoding="utf-8")
        (second_root / "note.txt").write_text("marker session-B", encoding="utf-8")
        first_run, first_events = await completed_files(
            client, sandbox, first["id"], "marker session-A"
        )
        _, second_events = await completed_files(client, sandbox, second["id"], "marker session-B")
        assert "session-B" not in json.dumps(first_events)
        assert "session-A" not in json.dumps(second_events)
        assert len(sandbox.commands) == 6

        # New run, new container, same session files. Root contents are never
        # copied to the other session or lost with the previous container.
        (first_root / "note.txt").write_text("marker session-A updated", encoding="utf-8")
        await completed_files(client, sandbox, first["id"], "marker session-A updated")
        command_count, creation_count = len(sandbox.commands), len(sandbox.created)
        replay = events(await client.get(f"/api/runs/{first_run['id']}/events"))
        assert replay == first_events
        cursor = replay[2]["sequence"]
        suffix = events(
            await client.get(
                f"/api/runs/{first_run['id']}/events",
                headers={"Last-Event-ID": f"{first_run['id']}:{cursor}"},
            ),
            first=cursor + 1,
        )
        assert suffix == replay[cursor + 1 :]
        assert len(sandbox.commands) == command_count
        assert len(sandbox.created) == creation_count

    restarted = ObservedSandbox(live_settings)
    async with api(live_settings, restarted, file_model) as (client, _):
        assert (first_root / "note.txt").read_text() == "marker session-A updated"
        assert (second_root / "note.txt").read_text() == "marker session-B"
        assert events(await client.get(f"/api/runs/{first_run['id']}/events")) == first_events
        assert not restarted.created and not restarted.commands
        await completed_files(client, restarted, first["id"], "marker session-A updated")


async def test_live_stop_kills_remote_command_before_cancelled_event(live_settings):
    class SlowSandbox(ObservedSandbox):
        def __init__(self, settings):
            super().__init__(settings)
            self.command_started = asyncio.Event()

        async def _command(self, sandbox, name, arguments):
            self.commands.append((sandbox.id, name))

            async def stdout(message):
                if "started" in message.text:
                    self.command_started.set()

            command = shlex.join(
                [
                    "/usr/local/bin/python",
                    "-I",
                    "-c",
                    "import time; print('started', flush=True); time.sleep(60)",
                ]
            )
            await sandbox.commands.run(
                command,
                opts=RunCommandOpts(working_directory="/workspace", timeout=timedelta(seconds=90)),
                handlers=ExecutionHandlers(on_stdout=stdout, skip_accumulation=True),
            )
            raise AssertionError("The long-running command completed instead of being cancelled")

    sandbox = SlowSandbox(live_settings)
    model_calls = []

    def model(request):
        model_calls.append(request)
        return model_stream(
            {"tool_calls": [tool_call("read_file", {"path": "note.txt"})]}, finish="tool_calls"
        )

    async with api(live_settings, sandbox, model) as (client, _):
        created = await session(client, "Live cancellation")
        root = SessionWorkspaces(live_settings.workspace_root).path_for("local", created["id"])
        (root / "note.txt").write_text("keep after cancellation", encoding="utf-8")
        run = data(await submit(client, created["id"], body=create_body(tools=["read_file"])), 202)
        await asyncio.wait_for(sandbox.command_started.wait(), timeout=60)
        cancelling = data(await client.post(f"/api/runs/{run['id']}/cancel"), 202)
        assert cancelling["status"] == "cancelling"
        terminal = await wait_terminal(client, run["id"])
        assert terminal["status"] == "cancelled", terminal["error"]
        assert run["id"] in sandbox.confirmed_deleted
        assert len(model_calls) == len(sandbox.commands) == 1
        assert (root / "note.txt").read_text() == "keep after cancellation"
        replay = events(await client.get(f"/api/runs/{run['id']}/events"))
        assert replay[-1]["event"]["type"] == "agent.cancelled"
        assert any(item["event"]["type"] == "tool.interrupted" for item in replay)
        assert not any(item["event"]["type"] == "tool.completed" for item in replay)


@pytest.mark.parametrize("document", ["text", "docx", "pdf", "xlsx", "pptx"])
async def test_live_uploaded_file_is_read_on_demand_and_survives_sandbox_cleanup(
    live_settings, document
):
    uploaded = None
    requests = []
    content = "附件内容：LIVE-UPLOAD-42".encode()
    uploaded_bytes = {
        "text": lambda: content,
        "docx": lambda: docx_bytes(paragraph(content.decode())),
        "pdf": lambda: pdf_bytes((content.decode(),)),
        "xlsx": lambda: xlsx_bytes(content.decode()),
        "pptx": lambda: pptx_bytes(content.decode()),
    }[document]()

    def model(request):
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 1:
            assert uploaded["path"] in json.dumps(payload, ensure_ascii=False)
            assert "LIVE-UPLOAD-42" not in json.dumps(payload)
            return model_stream(
                {"tool_calls": [tool_call("read_file", {"path": uploaded["path"]})]},
                finish="tool_calls",
            )
        tool_result = next(item for item in reversed(payload["messages"]) if item["role"] == "tool")
        value = json.loads(tool_result["content"])
        assert value["ok"] is True and content.decode() in value["data"]["content"]
        if document != "text":
            assert value["data"]["format"] == document
        return model_stream({"content": "文件中的标记是 LIVE-UPLOAD-42。"})

    sandbox = ObservedSandbox(live_settings)
    async with api(live_settings, sandbox, model) as (client, _):
        created = await session(client, "Live uploaded attachment")
        uploaded = data(
            await client.post(
                f"/api/sessions/{created['id']}/files",
                files={
                    "file": (
                        f"测试附件.{document if document != 'text' else 'txt'}",
                        uploaded_bytes,
                        "application/octet-stream" if document != "text" else "text/plain",
                    )
                },
            ),
            201,
        )
        run = data(
            await submit(
                client, created["id"], body=create_body(tools=[], attachments=[uploaded["id"]])
            ),
            202,
        )
        final = await wait_terminal(client, run["id"])
        assert final["status"] == "completed", final["error"]
        assert run["id"] in sandbox.confirmed_deleted
        assert len(requests) == 2 and len(sandbox.commands) == 1
        replay = events(await client.get(f"/api/runs/{run['id']}/events"))
        assert any(
            event["event"]["type"] == "tool.completed" and event["event"]["status"] == "success"
            for event in replay
        )

    async with api(live_settings, ObservedSandbox(live_settings), model) as (client, _):
        listed = data(await client.get(f"/api/sessions/{created['id']}/files"))["items"]
        assert listed == [uploaded]
        download = await client.get(f"/api/sessions/{created['id']}/files/{uploaded['id']}/content")
        assert download.content == uploaded_bytes
        assert events(await client.get(f"/api/runs/{run['id']}/events")) == replay
        assert len(requests) == 2
