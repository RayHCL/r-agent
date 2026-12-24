"""The execution boundary uses the real SDK models and a controllable remote peer."""

import asyncio
import base64
import json
import shlex
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from opensandbox.exceptions import SandboxApiException
from opensandbox.manager import SandboxManager
from opensandbox.models.execd import (
    Execution,
    ExecutionComplete,
    ExecutionError,
    OutputMessage,
)
from opensandbox.sandbox import Sandbox
from pydantic import SecretStr

from app.ocr_config import OCRConfig
from app.sandbox_backend import OpenSandboxBackend
from app.tool_context import ToolContext
from app.tools import ToolFailure


def settings(**overrides):
    return SimpleNamespace(
        **{
            "opensandbox_url": "http://127.0.0.1:8080",
            "opensandbox_api_key": SecretStr("private-api-key"),
            "opensandbox_image": "r-agent-tools:latest",
            "opensandbox_timeout_seconds": 300,
            "opensandbox_request_timeout_seconds": 0.1,
            "opensandbox_ready_timeout_seconds": 0.1,
            "opensandbox_tool_timeout_seconds": 0.1,
            "opensandbox_memory": "256Mi",
            "ocr": OCRConfig(enabled=False),
            **overrides,
        }
    )


def context(tmp_path, *, run="run_one", session="ses_one"):
    workspace = tmp_path / session
    workspace.mkdir(exist_ok=True)
    return ToolContext("local", session, run, "call_one", workspace)


class Remote:
    def __init__(self):
        self.creates = []
        self.commands = []
        self.instances = []
        self.kills = []
        self.closes = []
        self.output = '{"ok":true,"data":{"content":"hello"},"truncated":false}\n'
        self.stderr = ""
        self.execution_error = None
        self.exit_code = 0
        self.complete = True
        self.entered = asyncio.Event()
        self.create_entered = asyncio.Event()
        self.kill_entered = asyncio.Event()
        self.command_release = None
        self.create_release = None
        self.kill_release = None
        self.create_error = None
        self.kill_error = None
        self.close_error = None
        self.chunk_size = 19

    async def create(self, image, **kwargs):
        self.creates.append((image, kwargs))
        self.create_entered.set()
        if self.create_release:
            await self.create_release.wait()
        if self.create_error:
            raise self.create_error
        remote = self
        number = len(self.instances)

        class Instance:
            id = f"sandbox_{number}"

            @property
            def commands(self):
                return self

            async def run(self, command, *, opts, handlers):
                remote.commands.append((number, command, opts, handlers))
                remote.entered.set()
                if remote.command_release:
                    await remote.command_release.wait()
                for start in range(0, len(remote.output), remote.chunk_size):
                    await handlers.on_stdout(
                        OutputMessage(
                            text=remote.output[start : start + remote.chunk_size], timestamp=1
                        )
                    )
                if remote.stderr:
                    await handlers.on_stderr(OutputMessage(text=remote.stderr, timestamp=1))
                return Execution(
                    id="execution_one",
                    exit_code=remote.exit_code,
                    error=remote.execution_error,
                    complete=(
                        ExecutionComplete(timestamp=1, execution_time_in_millis=1)
                        if remote.complete
                        else None
                    ),
                )

            async def kill(self):
                remote.kills.append(number)
                remote.kill_entered.set()
                if remote.kill_release:
                    await remote.kill_release.wait()
                if remote.kill_error:
                    raise remote.kill_error

            async def close(self):
                remote.closes.append(number)
                if remote.close_error:
                    raise remote.close_error

        instance = Instance()
        self.instances.append(instance)
        return instance


@pytest.fixture
def peer():
    return Remote()


async def test_mount_and_command_are_server_owned_and_sdk_is_configured(peer, tmp_path):
    backend = OpenSandboxBackend(settings(), sandbox_factory=peer.create)
    ctx = context(tmp_path)
    arguments = {"path": "name'; $(cat /etc/passwd); 雪.txt"}
    result = await backend.execute("read_file", arguments, ctx)
    assert result.data == {"content": "hello"}
    image, options = peer.creates[0]
    assert image == "r-agent-tools:latest"
    assert "env" not in options
    assert options["resource"] == {"cpu": "1", "memory": "256Mi"}
    assert options["metadata"] == {"r-agent-run": "run_one"}
    assert options["network_policy"].default_action == "deny"
    (volume,) = options["volumes"]
    assert volume.host.path == str(ctx.workspace_root)
    assert volume.mount_path == "/workspace" and volume.read_only is True
    connection = options["connection_config"]
    assert connection.use_server_proxy is True
    assert connection.api_key == "private-api-key"
    assert connection.retry_policy.max_retries == 0
    assert connection.disable_metrics is True
    _, command, command_opts, handlers = peer.commands[0]
    assert isinstance(command, str)
    argv = shlex.split(command)
    assert argv[:5] == ["/usr/local/bin/python", "-I", "-m", "app.sandbox_worker", "read_file"]
    assert len(argv) == 6
    assert json.loads(base64.b64decode(argv[5])) == arguments
    assert "$" not in command and ";" not in command and "雪" not in command
    assert command_opts.working_directory == "/workspace"
    assert handlers.skip_accumulation is True
    assert "private-api-key" not in json.dumps(backend.snapshot())
    await backend.close()
    assert peer.kills == [0] and peer.closes == [0]


async def test_run_reuses_container_and_workspace_survives_release(peer, tmp_path):
    backend = OpenSandboxBackend(settings(), sandbox_factory=peer.create)
    ctx = context(tmp_path)
    saved = ctx.workspace_root / "persist.txt"
    saved.write_text("kept")
    await backend.execute("read_file", {"path": "persist.txt"}, ctx)
    await backend.execute("list_files", {}, replace(ctx, tool_call_id="call_two"))
    assert len(peer.creates) == 1
    await backend.release_run(ctx.run_id)
    await backend.release_run(ctx.run_id)
    assert peer.kills == [0]
    assert saved.read_text() == "kept"
    await backend.execute("search_text", {"query": "kept"}, replace(ctx, run_id="run_two"))
    assert peer.creates[1][1]["volumes"][0].host.path == str(ctx.workspace_root)
    await backend.close()


async def test_local_docker_wakes_before_create_and_only_for_new_containers(
    peer, tmp_path, monkeypatch
):
    requests = []

    def engine(request):
        assert not peer.creates or len(requests) == 2
        requests.append(request)
        assert request.method == "GET" and request.url.path == "/_ping"
        assert "authorization" not in request.headers
        return httpx.Response(503 if len(requests) == 1 else 200, text="OK")

    def transport(*, uds):
        assert uds == str(tmp_path / "docker.sock")
        return httpx.MockTransport(engine)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", transport)
    backend = OpenSandboxBackend(
        settings(
            opensandbox_docker_socket=tmp_path / "docker.sock", opensandbox_ready_timeout_seconds=1
        ),
        sandbox_factory=peer.create,
    )
    ctx = context(tmp_path)
    await backend.execute("list_files", {}, ctx)
    await backend.execute("list_files", {}, ctx)
    assert len(requests) == 2 and len(peer.creates) == 1 and len(peer.commands) == 2
    await backend.release_run(ctx.run_id)
    await backend.execute("list_files", {}, replace(ctx, run_id="run_two"))
    assert len(requests) == 3 and len(peer.creates) == 2
    await backend.close()


@pytest.mark.parametrize("mode", ["unavailable", "cancelled"])
async def test_docker_wake_failure_never_creates_or_claims_uncertain_cleanup(
    peer, tmp_path, monkeypatch, mode
):
    entered = asyncio.Event()
    statuses = []

    async def engine(request):
        entered.set()
        if mode == "cancelled":
            await asyncio.Event().wait()
        raise httpx.ConnectError("private socket path", request=request)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **_: httpx.MockTransport(engine))

    async def report(run_id, event):
        statuses.append(event["status"])

    async def no_manager(**kwargs):
        pytest.fail("No remote resource was created; no cleanup request is needed")

    backend = OpenSandboxBackend(
        settings(opensandbox_docker_socket=tmp_path / "docker.sock"),
        sandbox_factory=peer.create,
        manager_factory=no_manager,
        status_callback=report,
    )
    task = asyncio.create_task(backend.execute("list_files", {}, context(tmp_path)))
    await entered.wait()
    if mode == "cancelled":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 0.1)
    else:
        with pytest.raises(ToolFailure) as failure:
            await task
        assert failure.value.code == "sandbox_unavailable"
        assert "Docker is not ready" in str(failure.value)
        assert "private" not in str(failure.value)
    assert not peer.creates and not peer.commands and not backend._runs
    assert statuses == ["creating", "releasing", "failed"]
    await backend.close()


async def test_sessions_cannot_share_mount_or_override_a_run_binding(peer, tmp_path):
    backend = OpenSandboxBackend(settings(), sandbox_factory=peer.create)
    first, second = context(tmp_path), context(tmp_path, run="run_two", session="ses_two")
    await asyncio.gather(
        backend.execute("list_files", {}, first), backend.execute("list_files", {}, second)
    )
    assert {call[1]["volumes"][0].host.path for call in peer.creates} == {
        str(first.workspace_root),
        str(second.workspace_root),
    }
    with pytest.raises(ToolFailure, match="workspace does not match"):
        await backend.execute("list_files", {}, replace(second, run_id=first.run_id))
    await backend.close()


async def test_cancellation_kills_before_returning_and_prevents_more_execution(peer, tmp_path):
    peer.command_release = asyncio.Event()
    peer.kill_release = asyncio.Event()
    backend = OpenSandboxBackend(
        settings(opensandbox_request_timeout_seconds=1), sandbox_factory=peer.create
    )
    ctx = context(tmp_path)
    task = asyncio.create_task(backend.execute("list_files", {}, ctx))
    await peer.entered.wait()
    task.cancel()
    await peer.kill_entered.wait()
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    peer.kill_release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert peer.kills == [0] and peer.closes == [0]
    with pytest.raises(asyncio.CancelledError):
        await backend.execute("list_files", {}, ctx)
    assert len(peer.commands) == 1


async def test_cancel_during_create_drains_then_destroys_without_dispatch(peer, tmp_path):
    peer.create_release = asyncio.Event()
    backend = OpenSandboxBackend(settings(), sandbox_factory=peer.create)
    task = asyncio.create_task(backend.execute("list_files", {}, context(tmp_path)))
    await peer.create_entered.wait()
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    peer.create_release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not peer.commands
    assert peer.kills == [0] and peer.closes == [0]


async def test_timeout_terminates_remote_and_returns_structured_error(peer, tmp_path):
    peer.command_release = asyncio.Event()
    backend = OpenSandboxBackend(
        settings(opensandbox_tool_timeout_seconds=0.01), sandbox_factory=peer.create
    )
    with pytest.raises(ToolFailure) as failure:
        await backend.execute("search_text", {"query": "x"}, context(tmp_path))
    assert failure.value.code == "sandbox_timeout"
    assert peer.kills == [0]
    assert len(peer.commands) == 1


@pytest.mark.parametrize(
    "output,code",
    [
        ('{"ok":true,"data":{"content":"雪"},"truncated":true}', None),
        (
            '{"ok":false,"error":{"code":"file_not_found","message":"File not found.",'
            '"retryable":false},"truncated":false}',
            "file_not_found",
        ),
        ("not json secret", "sandbox_invalid_result"),
        ('{"ok":true,"data":[],"truncated":false}', "sandbox_invalid_result"),
        ('{"ok":1,"data":{},"truncated":false}', "sandbox_invalid_result"),
        ('{"ok":true,"data":{},"truncated":0}', "sandbox_invalid_result"),
        ('{"ok":true,"data":{},"truncated":false,"unexpected":1}', "sandbox_invalid_result"),
        ('{"ok":true,"data":{"n":NaN},"truncated":false}', "sandbox_invalid_result"),
        (
            '{"ok":false,"error":{"code":"x","message":"bad","retryable":0},"truncated":false}',
            "sandbox_invalid_result",
        ),
    ],
)
async def test_worker_result_contract(peer, tmp_path, output, code):
    peer.output = output
    backend = OpenSandboxBackend(settings(), sandbox_factory=peer.create)
    if code:
        with pytest.raises(ToolFailure) as failure:
            await backend.execute("read_file", {"path": "x"}, context(tmp_path))
        assert failure.value.code == code
        assert "secret" not in str(failure.value)
    else:
        result = await backend.execute("read_file", {"path": "x"}, context(tmp_path))
        assert result.truncated and result.data["content"] == "雪"
    await backend.close()


@pytest.mark.parametrize("stream", ["output", "stderr"])
async def test_output_overflow_aborts_without_unbounded_accumulation(peer, tmp_path, stream):
    setattr(peer, stream, "x" * 70000)
    peer.chunk_size = 10000
    backend = OpenSandboxBackend(settings(), sandbox_factory=peer.create)
    with pytest.raises(ToolFailure) as failure:
        await backend.execute("list_files", {}, context(tmp_path))
    assert failure.value.code == "tool_output_too_large"
    assert peer.kills == [0]


@pytest.mark.parametrize(
    "complete,exit_code,error,expected",
    [
        (False, 0, None, "sandbox_invalid_result"),
        (True, 1, None, "sandbox_execution_failed"),
        (
            True,
            0,
            ExecutionError(name="error", value="sensitive", timestamp=1),
            "sandbox_execution_failed",
        ),
    ],
)
async def test_execution_must_complete_successfully(
    peer, tmp_path, complete, exit_code, error, expected
):
    peer.complete, peer.exit_code, peer.execution_error = complete, exit_code, error
    backend = OpenSandboxBackend(settings(), sandbox_factory=peer.create)
    with pytest.raises(ToolFailure) as failure:
        await backend.execute("list_files", {}, context(tmp_path))
    assert failure.value.code == expected
    assert "sensitive" not in str(failure.value)
    assert peer.kills == [0]


async def test_service_failure_is_sanitized_and_never_runs_host_tools(peer, tmp_path):
    peer.create_error = RuntimeError("private-api-key /secret/file")

    async def unavailable_manager(**kwargs):
        raise RuntimeError("private-api-key")

    backend = OpenSandboxBackend(
        settings(), sandbox_factory=peer.create, manager_factory=unavailable_manager
    )
    with pytest.raises(ToolFailure) as failure:
        await backend.execute("list_files", {}, context(tmp_path))
    assert failure.value.code == "sandbox_cleanup_failed"
    assert "private" not in str(failure.value)
    assert not peer.commands
    assert backend._runs["run_one"].poisoned
    with pytest.raises(ToolFailure, match="terminations could not be confirmed"):
        await backend.close()


async def test_failed_cleanup_retains_handle_and_retry_never_reexecutes(peer, tmp_path):
    backend = OpenSandboxBackend(settings(), sandbox_factory=peer.create)
    ctx = context(tmp_path)
    await backend.execute("list_files", {}, ctx)
    peer.kill_error = RuntimeError("private response")
    with pytest.raises(ToolFailure) as failure:
        await backend.release_run(ctx.run_id)
    assert failure.value.code == "sandbox_cleanup_failed"
    assert peer.kills == [0, 0] and not peer.closes
    with pytest.raises(ToolFailure):
        await backend.execute("read_file", {"path": "x"}, ctx)
    assert len(peer.commands) == 1
    peer.kill_error = None
    await backend.release_run(ctx.run_id)
    assert peer.closes == [0]
    await backend.close()


async def test_expired_container_is_replaced_before_new_command(peer, tmp_path):
    backend = OpenSandboxBackend(settings(), sandbox_factory=peer.create)
    ctx = context(tmp_path)
    await backend.execute("list_files", {}, ctx)
    backend._runs[ctx.run_id].expires_at = 0
    await backend.execute("list_files", {}, ctx)
    assert len(peer.creates) == 2
    assert peer.kills == [0]
    assert [item[0] for item in peer.commands] == [0, 1]
    await backend.close()


async def test_already_expired_remote_is_successful_cleanup(peer, tmp_path):
    backend = OpenSandboxBackend(settings(), sandbox_factory=peer.create)
    ctx = context(tmp_path)
    await backend.execute("list_files", {}, ctx)
    peer.kill_error = SandboxApiException(status_code=404)
    await backend.release_run(ctx.run_id)
    assert peer.kills == [0] and peer.closes == [0]


async def test_close_releases_all_and_rejects_future_calls(peer, tmp_path):
    backend = OpenSandboxBackend(settings(), sandbox_factory=peer.create)
    await backend.execute("list_files", {}, context(tmp_path))
    await backend.execute("list_files", {}, context(tmp_path, run="run_two"))
    await backend.close()
    assert sorted(peer.kills) == [0, 1]
    with pytest.raises(ToolFailure) as failure:
        await backend.execute("list_files", {}, context(tmp_path, run="run_three"))
    assert failure.value.code == "sandbox_unavailable"


async def test_unknown_tool_and_pre_cancelled_context_do_not_create(peer, tmp_path):
    backend = OpenSandboxBackend(settings(), sandbox_factory=peer.create)
    ctx = context(tmp_path)
    with pytest.raises(ToolFailure) as failure:
        await backend.execute("shell", {}, ctx)
    assert failure.value.code == "tool_not_allowed"
    ctx.cancel()
    with pytest.raises(asyncio.CancelledError):
        await backend.execute("list_files", {}, ctx)
    assert not peer.creates


async def test_real_sdk_lifecycle_proxy_mount_command_and_sse_protocol(tmp_path):
    requests = []

    def server(request):
        requests.append(request)
        path = request.url.path
        if request.method == "POST" and path == "/v1/sandboxes":
            return httpx.Response(
                202,
                json={
                    "id": "container-1",
                    "status": {"state": "Running"},
                    "createdAt": "2026-10-27T00:00:00Z",
                    "entrypoint": ["sleep", "infinity"],
                },
            )
        if "/endpoints/" in path:
            port = path.rsplit("/", 1)[-1]
            return httpx.Response(
                200,
                json={
                    "endpoint": f"127.0.0.1:8080/v1/sandboxes/container-1/proxy/{port}",
                    "headers": {"X-EXECD-ACCESS-TOKEN": "exec-token"},
                },
            )
        if path.endswith("/ping"):
            return httpx.Response(200, json={})
        if path.endswith("/command"):
            body = json.loads(request.content)
            assert "argv" not in body
            argv = shlex.split(body["command"])
            assert argv[:5] == [
                "/usr/local/bin/python",
                "-I",
                "-m",
                "app.sandbox_worker",
                "list_files",
            ]
            assert len(argv) == 6 and json.loads(base64.b64decode(argv[5])) == {}
            stream = [
                {"type": "init", "text": "execution-1", "timestamp": 1},
                {
                    "type": "stdout",
                    "text": '{"ok":true,"data":{"entries":[]},"truncated":false}\n',
                    "timestamp": 2,
                },
                {"type": "execution_complete", "timestamp": 3, "execution_time": 1},
            ]
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text="".join("data: " + json.dumps(event) + "\n\n" for event in stream),
            )
        if request.method == "DELETE" and path == "/v1/sandboxes/container-1":
            return httpx.Response(204)
        raise AssertionError(f"Unexpected SDK request: {request.method} {path}")

    async def create(image, **kwargs):
        kwargs["connection_config"].transport = httpx.MockTransport(server)
        return await Sandbox.create(image, **kwargs)

    backend = OpenSandboxBackend(
        settings(opensandbox_tool_timeout_seconds=1), sandbox_factory=create
    )
    ctx = context(tmp_path)
    result = await backend.execute("list_files", {}, ctx)
    assert result.data == {"entries": []}
    await backend.release_run(ctx.run_id)
    create_request = requests[0]
    body = json.loads(create_request.content)
    assert body["volumes"][0] == {
        "name": "session-workspace",
        "host": {"path": str(ctx.workspace_root)},
        "mountPath": "/workspace",
        "readOnly": True,
    }
    assert body["networkPolicy"] == {"defaultAction": "deny", "egress": []}
    assert requests[-1].method == "DELETE"


async def test_unknown_create_outcome_is_reconciled_by_exact_run_metadata(peer, tmp_path):
    peer.create_error = RuntimeError("create response lost")
    queries, killed, closed = [], [], []

    class Manager:
        async def list_sandbox_infos(self, filter):
            queries.append(filter)
            return SimpleNamespace(
                sandbox_infos=[SimpleNamespace(id="orphan-1", metadata={"r-agent-run": "run_one"})],
                pagination=SimpleNamespace(has_next_page=False),
            )

        async def kill_sandbox(self, sandbox_id):
            killed.append(sandbox_id)

        async def close(self):
            closed.append(True)

    async def manager_factory(**kwargs):
        return Manager()

    backend = OpenSandboxBackend(
        settings(), sandbox_factory=peer.create, manager_factory=manager_factory
    )
    with pytest.raises(ToolFailure) as failure:
        await backend.execute("list_files", {}, context(tmp_path))
    assert failure.value.code == "sandbox_unavailable"
    assert queries[0].metadata == {"r-agent-run": "run_one"}
    assert killed == ["orphan-1"] and closed == [True]
    assert not backend._runs and not peer.commands


@pytest.mark.parametrize(
    "entries", [[], [SimpleNamespace(id="other", metadata={"r-agent-run": "different"})]]
)
async def test_unknown_create_empty_or_unrelated_listing_cannot_confirm_cleanup(
    peer, tmp_path, entries
):
    peer.create_error = RuntimeError("create response lost")

    class Manager:
        async def list_sandbox_infos(self, filter):
            return SimpleNamespace(
                sandbox_infos=entries, pagination=SimpleNamespace(has_next_page=False)
            )

        async def kill_sandbox(self, sandbox_id):
            pytest.fail("Must not delete an unrelated sandbox")

        async def close(self):
            pass

    async def manager_factory(**kwargs):
        return Manager()

    backend = OpenSandboxBackend(
        settings(), sandbox_factory=peer.create, manager_factory=manager_factory
    )
    with pytest.raises(ToolFailure) as failure:
        await backend.execute("list_files", {}, context(tmp_path))
    assert failure.value.code == "sandbox_cleanup_failed"
    assert backend._runs["run_one"].poisoned
    with pytest.raises(ToolFailure):
        await backend.release_run("run_one")
    assert not peer.commands


async def test_real_sdk_readiness_and_internal_kill_failure_needs_confirmed_cleanup(tmp_path):
    deletes = []
    fail_deletion = True

    def server(request):
        path = request.url.path
        if request.method == "POST" and path == "/v1/sandboxes":
            return httpx.Response(
                202,
                json={
                    "id": "created-but-not-ready",
                    "status": {"state": "Running"},
                    "createdAt": "2026-10-27T00:00:00Z",
                    "entrypoint": ["sleep", "infinity"],
                },
            )
        if "/endpoints/" in path:
            return httpx.Response(200, json={"endpoint": "127.0.0.1:8080/proxy"})
        if path.endswith("/ping"):
            return httpx.Response(500, text="unhealthy")
        if request.method == "DELETE":
            deletes.append(path)
            return (
                httpx.Response(500, text="deletion failed")
                if fail_deletion
                else httpx.Response(204)
            )
        raise AssertionError(f"Unexpected SDK request: {request.method} {path}")

    async def create(image, **kwargs):
        kwargs["connection_config"].transport = httpx.MockTransport(server)
        return await Sandbox.create(image, **kwargs)

    async def manager_factory(connection_config):
        connection_config.transport = httpx.MockTransport(server)
        return await SandboxManager.create(connection_config)

    backend = OpenSandboxBackend(
        settings(opensandbox_ready_timeout_seconds=0.01),
        sandbox_factory=create,
        manager_factory=manager_factory,
    )
    with pytest.raises(ToolFailure) as failure:
        await backend.execute("list_files", {}, context(tmp_path))
    assert failure.value.code == "sandbox_cleanup_failed"
    assert len(deletes) == 2  # SDK's best-effort deletion and our explicit reconciliation.
    assert backend._runs["run_one"].remote_id == "created-but-not-ready"
    assert backend._runs["run_one"].poisoned
    fail_deletion = False
    await backend.release_run("run_one")
    assert len(deletes) == 3
    assert not backend._runs


async def test_explicit_create_rejection_does_not_require_reconciliation(tmp_path):
    def server(request):
        assert request.method == "POST" and request.url.path == "/v1/sandboxes"
        return httpx.Response(403, text="image not allowed")

    async def create(image, **kwargs):
        kwargs["connection_config"].transport = httpx.MockTransport(server)
        return await Sandbox.create(image, **kwargs)

    async def forbidden_manager(**kwargs):
        pytest.fail("A rejected creation cannot have provisioned a container")

    backend = OpenSandboxBackend(
        settings(), sandbox_factory=create, manager_factory=forbidden_manager
    )
    with pytest.raises(ToolFailure) as failure:
        await backend.execute("list_files", {}, context(tmp_path))
    assert failure.value.code == "sandbox_unavailable"
    assert not backend._runs


async def test_release_racing_waiting_execute_cannot_create_untracked_sandbox(peer, tmp_path):
    backend = OpenSandboxBackend(settings(), sandbox_factory=peer.create)
    ctx = context(tmp_path)
    await backend.execute("list_files", {}, ctx)
    lock = backend._runs[ctx.run_id].lock
    await lock.acquire()
    release = asyncio.create_task(backend.release_run(ctx.run_id))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    execute = asyncio.create_task(backend.execute("list_files", {}, ctx))
    await asyncio.sleep(0)
    lock.release()
    await release
    with pytest.raises(ToolFailure) as failure:
        await execute
    assert failure.value.code == "sandbox_unavailable"
    assert len(peer.creates) == 1 and not backend._runs
