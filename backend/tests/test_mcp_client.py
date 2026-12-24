"""Exercise actual SDK transports against an isolated local MCP server."""

import asyncio
import json
import socket
import sys
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from mcp import types

from app.errors import GatewayError
from app.mcp_client import MCPClient, MCPConnection, _result, _tools

SERVER = """
import asyncio
import sys
from mcp.server.fastmcp import FastMCP
mcp = FastMCP("local-fixture", host="127.0.0.1", port=int(sys.argv[2]) if len(sys.argv)>2 else 8000)
count = 0
cancelled = 0
@mcp.tool(structured_output=False)
def increment(amount: int = 1) -> str:
    global count
    count += amount
    return str(count)
@mcp.tool(structured_output=False)
async def wait(seconds: float) -> str:
    global cancelled
    try:
        await asyncio.sleep(seconds)
        return "finished"
    except asyncio.CancelledError:
        cancelled += 1
        raise
@mcp.tool(structured_output=False)
def state() -> str:
    return str(cancelled)
@mcp.tool(structured_output=False)
def fail() -> str:
    raise ValueError("private-fixture-secret")
@mcp.tool(structured_output=True)
def structured() -> dict[str, int]:
    return {"answer": 42}
mcp.run(transport=sys.argv[1])
"""


@pytest.fixture
def server_script(tmp_path):
    path = tmp_path / "mcp_fixture.py"
    path.write_text(SERVER)
    return path


def stdio(script, **changes):
    return MCPConnection(
        server_id="local",
        revision="one",
        transport="stdio",
        command=sys.executable,
        args=[str(script), "stdio"],
        timeout_seconds=5,
        **changes,
    )


@pytest.fixture
def lifecycle_peers(monkeypatch):
    import app.mcp_client as module

    state = SimpleNamespace(
        exit_started=asyncio.Event(),
        allow_exit=asyncio.Event(),
        initializing=asyncio.Event(),
        hold_initialization=False,
        starts=[],
        active={},
        peak={},
    )

    class Session:
        async def call_tool(self, *args, **kwargs):
            return types.CallToolResult(content=[types.TextContent(type="text", text="OK")])

    @asynccontextmanager
    async def peer(connection):
        name = connection.server_id
        state.starts.append((name, connection.revision))
        state.active[name] = state.active.get(name, 0) + 1
        state.peak[name] = max(state.active[name], state.peak.get(name, 0))
        try:
            if name == "a" and connection.revision == "one" and state.hold_initialization:
                state.initializing.set()
                await asyncio.Event().wait()
            yield Session()
        finally:
            if name == "a" and connection.revision == "one":
                state.exit_started.set()
                await state.allow_exit.wait()
            state.active[name] -= 1

    monkeypatch.setattr(module, "_session", peer)
    return state


@pytest.mark.parametrize("operation", ["disconnect", "revision", "cancel_initialization"])
async def test_slow_peer_shutdown_does_not_block_other_servers(lifecycle_peers, operation):
    state = lifecycle_peers
    client = MCPClient()
    a = MCPConnection("a", "one", "stdio", timeout_seconds=3)
    b = MCPConnection("b", "one", "stdio", timeout_seconds=0.5)
    pending = None
    try:
        await client.call(b, "tool", {})
        if operation == "cancel_initialization":
            state.hold_initialization = True
            pending = asyncio.create_task(client.call(a, "tool", {}))
            await asyncio.wait_for(state.initializing.wait(), 1)
            pending.cancel()
        else:
            await client.call(a, "tool", {})
            pending = asyncio.create_task(
                client.disconnect("a")
                if operation == "disconnect"
                else client.call(replace(a, revision="two"), "tool", {})
            )
        await asyncio.wait_for(state.exit_started.wait(), 1)
        assert (await asyncio.wait_for(client.call(b, "tool", {}), 1)).content == "OK"
        assert not state.allow_exit.is_set() and not pending.done()
        assert state.starts.count(("b", "one")) == 1
    finally:
        state.allow_exit.set()
        if pending is not None:
            outcome = (await asyncio.gather(pending, return_exceptions=True))[0]
        await client.close()
    if operation == "cancel_initialization":
        assert isinstance(outcome, asyncio.CancelledError)
    else:
        assert not isinstance(outcome, BaseException)
    assert client._owners == {} and not any(state.active.values())
    assert all(peak == 1 for peak in state.peak.values())


async def test_cancelled_disconnect_finishes_cleanup_before_same_server_reconnect(lifecycle_peers):
    state = lifecycle_peers
    client = MCPClient()
    a = MCPConnection("a", "one", "stdio", timeout_seconds=3)
    pending = reconnect = None
    try:
        await client.call(a, "tool", {})
        owner = client._owners["a"]
        pending = asyncio.create_task(client.disconnect("a"))
        await asyncio.wait_for(state.exit_started.wait(), 1)
        pending.cancel()
        await asyncio.sleep(0)
        pending.cancel()
        reconnect = asyncio.create_task(client.call(replace(a, revision="two"), "tool", {}))
        await asyncio.sleep(0)
        assert not pending.done() and not reconnect.done()
        assert ("a", "two") not in state.starts
        state.allow_exit.set()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert owner.task.done()
        assert (await reconnect).content == "OK"
        assert state.peak["a"] == 1
    finally:
        state.allow_exit.set()
        await asyncio.gather(
            *(task for task in (pending, reconnect) if task), return_exceptions=True
        )
        await client.close()
    assert client._owners == {} and not any(state.active.values())


async def test_client_close_during_revision_cleanup_never_starts_a_replacement(lifecycle_peers):
    state = lifecycle_peers
    client = MCPClient()
    a = MCPConnection("a", "one", "stdio", timeout_seconds=3)
    replacement = shutdown = None
    try:
        await client.call(a, "tool", {})
        replacement = asyncio.create_task(client.call(replace(a, revision="two"), "tool", {}))
        await asyncio.wait_for(state.exit_started.wait(), 1)
        shutdown = asyncio.create_task(client.close())
        await asyncio.sleep(0)
        state.allow_exit.set()
        with pytest.raises(GatewayError) as error:
            await replacement
        assert error.value.detail.code == "mcp_connection_error"
        await shutdown
        assert ("a", "two") not in state.starts
    finally:
        state.allow_exit.set()
        await asyncio.gather(
            *(task for task in (replacement, shutdown) if task), return_exceptions=True
        )
        await client.close()
    assert client._owners == {} and not any(state.active.values())


@asynccontextmanager
async def http_server(script, transport, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1,::1")
    with socket.socket() as port_socket:
        port_socket.bind(("127.0.0.1", 0))
        port = port_socket.getsockname()[1]
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(script),
        transport,
        str(port),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with httpx.AsyncClient(trust_env=False) as client:
            for _ in range(100):
                try:
                    await client.get(f"http://127.0.0.1:{port}/", timeout=0.1)
                    break
                except httpx.TransportError:
                    await asyncio.sleep(0.03)
            else:
                raise AssertionError("Fixture server did not start")
        yield f"http://127.0.0.1:{port}/{'sse' if transport == 'sse' else 'mcp'}"
    finally:
        if process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 3)
            except TimeoutError:
                process.kill()
                await process.wait()


async def test_stdio_discovery_is_ephemeral_calls_preserve_process_state_and_revision_restarts(
    server_script,
):
    client = MCPClient()
    connection = stdio(server_script)
    try:
        tools = await client.discover(connection)
        assert {tool.name for tool in tools} == {"increment", "wait", "state", "fail", "structured"}
        assert client._owners == {}
        assert (await client.call(connection, "increment", {})).content == "1"
        assert (await client.call(connection, "increment", {"amount": 2})).content == "3"
        owner = client._owners[connection.server_id]
        result = await client.call(replace(connection, revision="two"), "increment", {})
        assert result.content == "1" and owner.task.done()
        await client.disconnect(connection.server_id)
        assert client._owners == {}
    finally:
        owners = list(client._owners.values())
        await client.close()
        assert all(owner.task.done() for owner in owners)


@pytest.mark.parametrize("transport", ["streamable-http", "sse"])
async def test_http_transports_discover_and_call_tools(server_script, transport, monkeypatch):
    async with http_server(server_script, transport, monkeypatch) as url:
        connection = MCPConnection(
            server_id="remote",
            revision="one",
            transport=transport.replace("-", "_"),
            url=url,
            timeout_seconds=5,
        )
        client = MCPClient()
        try:
            assert len(await client.discover(connection)) == 5
            assert (await client.call(connection, "increment", {"amount": 4})).content == "4"
            assert (await client.call(connection, "increment", {"amount": 2})).content == "6"
        finally:
            await client.close()


async def test_tool_error_and_structured_results_are_preserved_without_secrets(server_script):
    client = MCPClient()
    connection = stdio(server_script, env={"PRIVATE": "private-fixture-secret"})
    try:
        failed = await client.call(connection, "fail", {})
        assert failed.is_error and "private-fixture-secret" not in failed.content
        structured = await client.call(connection, "structured", {})
        assert json.loads(structured.content)["structuredContent"] == {"answer": 42}
        assert not structured.is_error
    finally:
        await client.close()


async def test_cancelling_one_call_notifies_server_without_stopping_other_calls(server_script):
    client = MCPClient()
    connection = stdio(server_script)
    try:
        await client.call(connection, "state", {})  # Wait for process initialization.
        task = asyncio.create_task(client.call(connection, "wait", {"seconds": 60}))
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (await client.call(connection, "increment", {})).content == "1"
        for _ in range(30):
            if (await client.call(connection, "state", {})).content == "1":
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("Server did not receive the cancellation notification")
    finally:
        await client.close()


async def test_deadline_returns_safe_timeout_and_never_retries(server_script):
    client = MCPClient()
    connection = replace(stdio(server_script), timeout_seconds=1.5)
    try:
        await client.call(connection, "state", {})
        with pytest.raises(GatewayError) as error:
            await client.call(connection, "wait", {"seconds": 60})
        assert error.value.detail.code == "mcp_timeout"
        assert (await client.call(connection, "state", {})).content == "1"
    finally:
        await client.close()


async def test_missing_stdio_executable_is_sanitized():
    client = MCPClient()
    connection = MCPConnection("missing", "one", "stdio", command="/missing/private-secret")
    with pytest.raises(GatewayError) as error:
        await client.discover(connection)
    assert error.value.detail.code == "mcp_connection_error"
    assert "private-secret" not in str(error.value)
    await client.close()


async def test_discovery_paginates_and_rejects_cursor_loops_and_duplicate_names():
    class Session:
        def __init__(self, mode):
            self.calls = 0
            self.mode = mode

        async def list_tools(self, *, params):
            self.calls += 1
            if self.mode == "duplicate":
                name = "one"
            else:
                name = str(self.calls)
            return types.ListToolsResult(
                tools=[types.Tool(name=name, inputSchema={"type": "object"})],
                nextCursor="next" if self.calls == 1 or self.mode == "loop" else None,
            )

    connection = MCPConnection("test", "one", "stdio")
    assert [tool.name for tool in await _tools(Session("valid"), connection)] == ["1", "2"]
    for mode in ("duplicate", "loop"):
        with pytest.raises(ValueError):
            await _tools(Session(mode), connection)


def test_nontext_content_is_preserved_and_oversize_rejected():
    connection = MCPConnection("test", "one", "stdio")
    result = _result(
        types.CallToolResult(
            content=[types.ImageContent(type="image", data="abc", mimeType="image/png")]
        ),
        connection,
    )
    assert json.loads(result.content)["content"][0]["data"] == "abc"
    with pytest.raises(ValueError):
        _result(
            types.CallToolResult(content=[types.TextContent(type="text", text="x" * 1_048_577)]),
            connection,
        )


@pytest.mark.parametrize(
    "status,code", [(401, "mcp_auth_error"), (403, "mcp_auth_error"), (500, "mcp_connection_error")]
)
async def test_http_errors_and_sdk_logs_never_echo_credentials(monkeypatch, status, code, caplog):
    import logging

    import app.mcp_client as module

    original = httpx.AsyncClient
    requests = []

    def response(request):
        requests.append(request)
        return httpx.Response(status, text="private-auth-secret")

    monkeypatch.setattr(
        module.httpx,
        "AsyncClient",
        lambda **kwargs: original(transport=httpx.MockTransport(response), **kwargs),
    )
    caplog.set_level(logging.DEBUG)
    client = MCPClient()
    connection = MCPConnection(
        "remote",
        "one",
        "streamable_http",
        url="https://mcp.test/service",
        headers={"Authorization": "Bearer private-auth-secret"},
    )
    with pytest.raises(GatewayError) as error:
        await client.discover(connection)
    assert error.value.detail.code == code
    assert len(requests) == 1
    assert requests[0].headers["authorization"] == "Bearer private-auth-secret"
    assert "private-auth-secret" not in str(error.value) + caplog.text + repr(connection)
    await client.close()


async def test_last_caller_cancellation_closes_pending_initialization(monkeypatch):
    import app.mcp_client as module

    started, cleaned = asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def pending(connection):
        try:
            started.set()
            await asyncio.Event().wait()
            yield None
        finally:
            cleaned.set()

    monkeypatch.setattr(module, "_session", pending)
    client = MCPClient()
    connection = MCPConnection("pending", "one", "stdio")
    task = asyncio.create_task(client.call(connection, "tool", {}))
    await started.wait()
    owner = client._owners["pending"]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cleaned.is_set() and owner.task.done()
    assert client._owners == {}
    await client.close()


async def test_owner_shutdown_escalates_when_transport_exit_stalls(monkeypatch):
    import app.mcp_client as module

    exited = asyncio.Event()

    class Session:
        async def call_tool(self, *args, **kwargs):
            return types.CallToolResult(content=[types.TextContent(type="text", text="OK")])

    @asynccontextmanager
    async def slow_exit(connection):
        try:
            yield Session()
        finally:
            try:
                await asyncio.Event().wait()
            finally:
                exited.set()

    monkeypatch.setattr(module, "_session", slow_exit)
    monkeypatch.setattr(module, "CLOSE_GRACE_SECONDS", 0.02)
    monkeypatch.setattr(module, "CLOSE_CANCEL_SECONDS", 0.1)
    client = MCPClient()
    connection = MCPConnection("stall", "one", "stdio")
    await client.call(connection, "tool", {})
    owner = client._owners["stall"]
    await asyncio.wait_for(client.disconnect("stall"), 1)
    assert owner.task.done() and exited.is_set()
    await client.close()


async def test_invalid_discovered_schema_is_protocol_error(monkeypatch):
    import app.mcp_client as module

    class Session:
        async def list_tools(self, **kwargs):
            return types.ListToolsResult(
                tools=[
                    types.Tool(
                        name="invalid",
                        inputSchema={"type": "object", "properties": {"x": {"type": "bogus"}}},
                    )
                ]
            )

    @asynccontextmanager
    async def local(connection):
        yield Session()

    monkeypatch.setattr(module, "_session", local)
    client = MCPClient()
    with pytest.raises(GatewayError) as error:
        await client.discover(MCPConnection("schema", "one", "stdio"))
    assert error.value.detail.code == "mcp_protocol_error"
    await client.close()


@pytest.mark.parametrize("secret", ['private"key\nline\\tail', '": '])
def test_structured_result_redacts_secret_values_and_keys_before_json_encoding(secret):
    connection = MCPConnection("secret", "one", "stdio", env={"TOKEN": secret})
    response = types.CallToolResult(
        content=[types.TextContent(type="text", text=f"before {secret} after")],
        structuredContent={secret: {"nested": [secret, f"prefix {secret} suffix"]}},
    )
    parsed = json.loads(_result(response, connection).content)
    assert parsed["content"][0]["text"] == "before [redacted] after"
    assert parsed["structuredContent"] == {
        "[redacted]": {"nested": ["[redacted]", "prefix [redacted] suffix"]}
    }
    assert secret not in repr(parsed)
    plain = _result(types.CallToolResult(content=response.content), connection)
    assert plain.content == "before [redacted] after"
