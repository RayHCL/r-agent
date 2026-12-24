"""MCP transport boundary with private credentials and task-owned persistent sessions."""

import asyncio
import json
import logging
import os
from contextlib import AsyncExitStack, asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Literal

import httpx
from jsonschema.exceptions import SchemaError
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.sse import sse_client
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError
from pydantic import ValidationError

from app.errors import GatewayError
from app.tools import ExternalToolResult, validate_tool_schema

# The SDK's diagnostic logs include entire JSON-RPC payloads, including server
# errors and echoed credentials. Our boundary exposes only fixed error categories.
for _logger_name in (
    "mcp.client.sse",
    "mcp.client.stdio",
    "mcp.client.streamable_http",
    "mcp.client.session",
    "mcp.shared.session",
):
    logging.getLogger(_logger_name).disabled = True

MAX_TOOLS = 256
MAX_PAGES = 32
MAX_RESULT_BYTES = 1_048_576
MAX_SCHEMA_BYTES = 65_536
CLOSE_GRACE_SECONDS = 5
CLOSE_CANCEL_SECONDS = 3


@dataclass(frozen=True, slots=True)
class MCPConnection:
    server_id: str
    revision: str
    transport: Literal["stdio", "streamable_http", "sse"]
    url: str | None = None
    command: str | None = None
    args: list[str] = field(default_factory=list, repr=False)
    env: dict[str, str] = field(default_factory=dict, repr=False)
    headers: dict[str, str] = field(default_factory=dict, repr=False)
    timeout_seconds: float = 30


@dataclass(frozen=True, slots=True)
class MCPTool:
    name: str
    description: str
    input_schema: dict


def _failure(exc: BaseException) -> GatewayError:
    if isinstance(exc, GatewayError):
        return exc
    if isinstance(exc, BaseExceptionGroup):
        errors = [_failure(child) for child in exc.exceptions]
        for code in ("mcp_auth_error", "mcp_timeout", "mcp_protocol_error"):
            if match := next((error for error in errors if error.detail.code == code), None):
                return match
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)) or (
        isinstance(exc, McpError) and exc.error.code == 408
    ):
        return GatewayError("mcp_timeout", "The MCP operation timed out.", 504, True)
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in {401, 403}:
        return GatewayError("mcp_auth_error", "The MCP server rejected authentication.", 502)
    if isinstance(exc, (McpError, ValidationError, SchemaError, ValueError, RecursionError)):
        return GatewayError(
            "mcp_protocol_error", "The MCP server returned an invalid response.", 502
        )
    return GatewayError(
        "mcp_connection_error", "Cannot communicate with the MCP server.", 502, True
    )


def _scrub(text: str, connection: MCPConnection) -> str:
    secrets = set(connection.env.values()) | set(connection.headers.values())
    secrets.update(secret[7:] for secret in tuple(secrets) if secret.lower().startswith("bearer "))
    for secret in sorted(secrets, key=len, reverse=True):
        if secret:
            text = text.replace(secret, "[redacted]")
    return text


def _scrub_values(value, connection: MCPConnection):
    # Redact before JSON encoding: quotes, backslashes and newlines in a secret
    # otherwise become escaped sequences and no longer match the original value.
    if isinstance(value, str):
        return _scrub(value, connection)
    if isinstance(value, dict):
        return {
            _scrub(key, connection): _scrub_values(child, connection)
            for key, child in value.items()
        }
    if isinstance(value, list):
        return [_scrub_values(child, connection) for child in value]
    return value


class _ClientSession(ClientSession):
    async def send_request(self, request, result_type, *args, **kwargs):
        # SDK v1 assigns this ID synchronously before its first await. Capturing it
        # here lets us cancel only this caller's request on a shared MCP session.
        request_id = self._request_id
        try:
            return await super().send_request(request, result_type, *args, **kwargs)
        except asyncio.CancelledError:

            async def notify():
                try:
                    async with asyncio.timeout(1):
                        await self.send_notification(
                            types.ClientNotification(
                                types.CancelledNotification(
                                    params=types.CancelledNotificationParams(
                                        requestId=request_id, reason="Client stopped the operation."
                                    )
                                )
                            )
                        )
                except Exception:
                    pass

            task = asyncio.create_task(notify())
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                # The notification remains bounded even if shutdown cancels twice.
                task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
            raise


@asynccontextmanager
async def _session(connection: MCPConnection):
    async with AsyncExitStack() as stack:
        async with asyncio.timeout(connection.timeout_seconds):
            if connection.transport == "stdio":
                errlog = stack.enter_context(open(os.devnull, "w"))
                streams = await stack.enter_async_context(
                    stdio_client(
                        StdioServerParameters(
                            command=connection.command or "",
                            args=connection.args,
                            env=connection.env,
                        ),
                        errlog=errlog,
                    )
                )
            elif connection.transport == "streamable_http":

                async def bound_termination(request):
                    if request.method == "DELETE":
                        request.extensions["timeout"] = httpx.Timeout(2).as_dict()

                client = await stack.enter_async_context(
                    httpx.AsyncClient(
                        headers=connection.headers,
                        timeout=connection.timeout_seconds,
                        follow_redirects=False,
                        event_hooks={"request": [bound_termination]},
                    )
                )
                streams = await stack.enter_async_context(
                    streamable_http_client(connection.url or "", http_client=client)
                )
            elif connection.transport == "sse":

                def factory(**kwargs):
                    return httpx.AsyncClient(**kwargs, follow_redirects=False)

                streams = await stack.enter_async_context(
                    sse_client(
                        connection.url or "",
                        headers=connection.headers,
                        timeout=connection.timeout_seconds,
                        sse_read_timeout=max(connection.timeout_seconds, 300),
                        httpx_client_factory=factory,
                    )
                )
            else:
                raise ValueError("Unsupported MCP transport")
            session = await stack.enter_async_context(
                _ClientSession(
                    streams[0],
                    streams[1],
                    client_info=types.Implementation(name="r-agent", version="1.0"),
                )
            )
            initialized = await session.initialize()
            if initialized.capabilities.tools is None:
                raise ValueError("MCP server does not expose tools")
        yield session


async def _tools(session: ClientSession, connection: MCPConnection) -> list[MCPTool]:
    tools: list[MCPTool] = []
    names: set[str] = set()
    cursors: set[str] = set()
    cursor = None
    for _ in range(MAX_PAGES):
        page = await session.list_tools(params=types.PaginatedRequestParams(cursor=cursor))
        for tool in page.tools:
            if not tool.name or len(tool.name) > 256 or tool.name in names:
                raise ValueError("Invalid or duplicate MCP tool name")
            if len(tools) >= MAX_TOOLS:
                raise ValueError("Too many MCP tools")
            schema = tool.inputSchema
            encoded = json.dumps(schema, allow_nan=False)
            if len(encoded.encode()) > MAX_SCHEMA_BYTES:
                raise ValueError("MCP tool schema is too large")
            validate_tool_schema(schema)
            description = tool.description or ""
            if len(description) > 16000:
                raise ValueError("MCP tool description is too large")
            names.add(tool.name)
            tools.append(MCPTool(tool.name, _scrub(description, connection), deepcopy(schema)))
        cursor = page.nextCursor
        if cursor is None:
            return tools
        if not cursor or cursor in cursors:
            raise ValueError("Invalid MCP pagination")
        cursors.add(cursor)
    raise ValueError("Too many MCP tool pages")


def _result(result: types.CallToolResult, connection: MCPConnection) -> ExternalToolResult:
    # Preserve text naturally. Structured/non-text results remain JSON so the
    # text-only Agent contract never silently drops a server's content blocks.
    if result.structuredContent is None and all(part.type == "text" for part in result.content):
        content = _scrub("\n\n".join(part.text for part in result.content), connection)
    else:
        content = json.dumps(
            _scrub_values(
                result.model_dump(mode="json", exclude_none=True, exclude={"meta"}), connection
            ),
            ensure_ascii=False,
            allow_nan=False,
        )
    if len(content.encode()) > MAX_RESULT_BYTES:
        raise ValueError("MCP result is too large")
    return ExternalToolResult(content=content, is_error=result.isError)


class _Owner:
    def __init__(self, connection: MCPConnection):
        self.connection = connection
        self.ready = asyncio.get_running_loop().create_future()
        self.ready.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        self.stop = asyncio.Event()
        self.failure: GatewayError | None = None
        self.users = 0
        self.task = asyncio.create_task(self._serve(), name=f"mcp:{connection.server_id}")

    async def _serve(self):
        try:
            async with _session(self.connection) as session:
                self.ready.set_result(session)
                await self.stop.wait()
        except asyncio.CancelledError:
            self.failure = _failure(RuntimeError("MCP session closed"))
        except Exception as exc:
            self.failure = _failure(exc)
        finally:
            if not self.ready.done():
                self.ready.set_exception(self.failure or _failure(RuntimeError()))

    async def close(self):
        self.stop.set()
        if not self.ready.done():
            self.task.cancel()
        _, pending = await asyncio.wait({self.task}, timeout=CLOSE_GRACE_SECONDS)
        if pending:
            self.task.cancel()
            _, pending = await asyncio.wait({self.task}, timeout=CLOSE_CANCEL_SECONDS)
            if pending:
                self.task.cancel()
                self.task.add_done_callback(
                    lambda done: None if done.cancelled() else done.exception()
                )


class MCPClient:
    def __init__(self):
        self._owners: dict[str, _Owner] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._closed = False

    def _server_lock(self, server_id: str) -> asyncio.Lock:
        return self._locks.setdefault(server_id, asyncio.Lock())

    async def _retire(self, server_id: str, owner: _Owner) -> None:
        # Caller owns this server's lifecycle lock. Keep it until cleanup ends,
        # including repeated cancellation, so a reconnect cannot overlap the old peer.
        cleanup = asyncio.create_task(owner.close())
        cancelled = False
        while True:
            try:
                await asyncio.shield(cleanup)
                break
            except asyncio.CancelledError:
                cancelled = True
                if cleanup.done():
                    cleanup.result()
                    break
        if self._owners.get(server_id) is owner:
            self._owners.pop(server_id)
        if cancelled:
            raise asyncio.CancelledError

    async def discover(self, connection: MCPConnection) -> list[MCPTool]:
        try:
            async with asyncio.timeout(connection.timeout_seconds):
                async with _session(connection) as session:
                    return await _tools(session, connection)
        except Exception as exc:
            raise _failure(exc) from None

    async def call(
        self, connection: MCPConnection, tool_name: str, arguments: dict
    ) -> ExternalToolResult:
        owner = None
        acquired = False
        try:
            async with asyncio.timeout(connection.timeout_seconds):
                async with self._server_lock(connection.server_id):
                    if self._closed:
                        raise RuntimeError("MCP client is closed")
                    owner = self._owners.get(connection.server_id)
                    if owner and (owner.connection != connection or owner.task.done()):
                        await self._retire(connection.server_id, owner)
                        owner = None
                        if self._closed:
                            raise RuntimeError("MCP client is closed")
                    if owner is None:
                        owner = _Owner(connection)
                        self._owners[connection.server_id] = owner
                    owner.users += 1
                    acquired = True
                session = await asyncio.shield(owner.ready)
                if owner.task.done():
                    raise owner.failure or RuntimeError("MCP session closed")
                # No automatic retry: remote tool calls can have external effects.
                result = await session.call_tool(
                    tool_name,
                    deepcopy(arguments),
                    read_timeout_seconds=timedelta(seconds=connection.timeout_seconds),
                )
                return _result(result, connection)
        except Exception as exc:
            raise _failure(exc) from None
        finally:
            if acquired:
                owner.users -= 1
                # If every waiting Run stopped before initialization finished,
                # stop its pending process/connection promptly as well.
                if owner.users == 0 and not owner.ready.done():
                    async with self._server_lock(connection.server_id):
                        if self._owners.get(connection.server_id) is owner:
                            await self._retire(connection.server_id, owner)

    async def disconnect(self, server_id: str) -> None:
        async with self._server_lock(server_id):
            owner = self._owners.get(server_id)
            if owner:
                await self._retire(server_id, owner)

    async def close(self) -> None:
        # No await between closing admission and taking the snapshot. Include
        # locks whose owner is currently retiring so shutdown also waits for them.
        self._closed = True
        servers = set(self._owners) | set(self._locks)
        await asyncio.gather(*(self.disconnect(server_id) for server_id in servers))
