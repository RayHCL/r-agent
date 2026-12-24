"""Persistent MCP configuration and runtime tool registration for the local workspace."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from time import monotonic
from typing import Literal
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import APIRouter, Depends, Request
from jsonschema.exceptions import SchemaError
from pydantic import Field, SecretStr, ValidationError, field_validator, model_validator

from app.contracts import ApiResponse, ContractModel, ErrorResponse, JsonValue
from app.errors import GatewayError
from app.mcp_client import MCPClient, MCPConnection, MCPTool
from app.model_settings import check_configuration_request
from app.persistence import Repository
from app.request_security import check_origin
from app.service import ModelService
from app.tools import ExternalTool, ExternalToolResult, ToolRegistry

Transport = Literal["stdio", "streamable_http", "sse"]
SERVER_ID = r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,31}$"


class MCPFields(ContractModel):
    name: str = Field(min_length=1, max_length=100)
    transport: Transport
    url: str | None = Field(default=None, max_length=2048)
    command: str | None = Field(default=None, max_length=2048)
    args: list[str] = Field(default_factory=list, max_length=100)
    timeout_seconds: float = Field(default=30, ge=1, le=120)
    enabled: bool = False

    @field_validator("name", "url", "command")
    @classmethod
    def text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value or any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError("Invalid MCP configuration text")
        return value

    @field_validator("args")
    @classmethod
    def arguments(cls, values: list[str]) -> list[str]:
        if any(len(value) > 8192 or "\x00" in value for value in values):
            raise ValueError("Invalid process argument")
        return values

    @model_validator(mode="after")
    def endpoint(self):
        if self.transport == "stdio":
            if not self.command:
                raise ValueError("A command is required")
            self.url = None
        else:
            if not self.url:
                raise ValueError("A URL is required")
            parts = urlsplit(self.url)
            if (
                parts.scheme not in {"http", "https"}
                or not parts.hostname
                or parts.username
                or parts.password
                or parts.query
                or parts.fragment
                or any(c.isspace() for c in self.url)
            ):
                raise ValueError("Invalid MCP URL")
            _ = parts.port
            self.command = None
            self.args = []
        return self


class MCPCredentials(ContractModel):
    headers: dict[str, SecretStr] | None = Field(default=None, exclude=True, repr=False)
    env: dict[str, SecretStr] | None = Field(default=None, exclude=True, repr=False)

    @field_validator("headers", "env")
    @classmethod
    def secrets(cls, values, info):
        if values is None:
            return values
        if len(values) > 100:
            raise ValueError("Too many credential entries")
        seen = set()
        for key, value in values.items():
            normalized = key.lower() if info.field_name == "headers" else key
            pattern = (
                r"[!#$%&'*+.^_`|~0-9A-Za-z-]+"
                if info.field_name == "headers"
                else r"[A-Za-z_][A-Za-z0-9_]*"
            )
            if len(key) > 256 or not re.fullmatch(pattern, key) or normalized in seen:
                raise ValueError("Invalid credential key")
            seen.add(normalized)
            if info.field_name == "headers" and normalized in {
                "host",
                "content-length",
                "content-type",
                "accept",
                "connection",
                "mcp-session-id",
                "mcp-protocol-version",
                "transfer-encoding",
            }:
                raise ValueError("Reserved MCP transport header")
            secret = value.get_secret_value()
            if (
                len(secret) > 8192
                or "\x00" in secret
                or (
                    info.field_name == "headers"
                    and any(ord(c) < 32 or ord(c) == 127 for c in secret)
                )
            ):
                raise ValueError("Invalid credential value")
        return values


class CreateMCPServer(MCPFields, MCPCredentials):
    id: str = Field(pattern=SERVER_ID)


class TestMCPServer(MCPFields, MCPCredentials):
    saved_server_id: str | None = Field(default=None, pattern=SERVER_ID)


class UpdateMCPServer(MCPCredentials):
    name: str | None = None
    transport: Transport | None = None
    url: str | None = None
    command: str | None = None
    args: list[str] | None = None
    timeout_seconds: float | None = None
    enabled: bool | None = None

    @model_validator(mode="after")
    def reject_null(self):
        nullable = {"url", "command", "env", "headers"}
        if any(getattr(self, key) is None for key in self.model_fields_set - nullable):
            raise ValueError("Invalid null configuration")
        return self


class MCPToolView(ContractModel):
    name: str
    remote_name: str
    description: str
    parameters: dict[str, JsonValue]


class MCPServerView(MCPFields):
    id: str
    header_names: list[str]
    env_names: list[str]
    tools: list[MCPToolView]
    tool_count: int


class MCPTestResult(ContractModel):
    ok: Literal[True] = True
    latency_ms: int
    tools: list[MCPToolView]


class MCPDeleted(ContractModel):
    id: str
    deleted: Literal[True] = True


@dataclass(frozen=True)
class SavedMCP:
    id: str
    config: MCPFields
    revision: str
    tools: list[MCPToolView] = field(default_factory=list)
    headers: dict[str, SecretStr] = field(default_factory=dict, repr=False)
    env: dict[str, SecretStr] = field(default_factory=dict, repr=False)

    def connection(self) -> MCPConnection:
        return MCPConnection(
            server_id=self.id,
            revision=self.revision,
            transport=self.config.transport,
            url=self.config.url,
            command=self.config.command,
            args=list(self.config.args),
            headers={key: value.get_secret_value() for key, value in self.headers.items()},
            env={key: value.get_secret_value() for key, value in self.env.items()},
            timeout_seconds=self.config.timeout_seconds,
        )

    def secret_values(self) -> list[str]:
        values = {
            value.get_secret_value() for value in (*self.headers.values(), *self.env.values())
        }
        for key, value in self.headers.items():
            if key.lower() == "authorization" and " " in value.get_secret_value():
                values.add(value.get_secret_value().split(" ", 1)[1])
        return sorted((value for value in values if value), key=len, reverse=True)

    def redact(self, text: str) -> str:
        for value in self.secret_values():
            text = text.replace(value, "[redacted]")
        return text

    def contains_secret(self, value: object) -> bool:
        if isinstance(value, str):
            return self.redact(value) != value
        if isinstance(value, dict):
            return any(
                self.contains_secret(key) or self.contains_secret(item)
                for key, item in value.items()
            )
        if isinstance(value, list):
            return any(self.contains_secret(item) for item in value)
        return False

    def redact_result(self, content: str) -> str:
        def scrub(value):
            if isinstance(value, str):
                return self.redact(value)
            if isinstance(value, dict):
                return {self.redact(key): scrub(item) for key, item in value.items()}
            if isinstance(value, list):
                return [scrub(item) for item in value]
            return value

        try:
            value = json.loads(content)
        except ValueError:
            return self.redact(content)
        if isinstance(value, (str, dict, list)):
            # Redact JSON values before serialization so credentials containing
            # quotes or JSON delimiters cannot leak or damage the result format.
            return json.dumps(scrub(value), ensure_ascii=False)
        return self.redact(content)


class MCPConfigurationStore:
    def __init__(
        self, repository: Repository, service: ModelService, tools: ToolRegistry, client: MCPClient
    ):
        self.repository, self.service, self.tools, self.client = repository, service, tools, client
        self.servers: dict[str, SavedMCP] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def lock(self, server_id: str) -> asyncio.Lock:
        return self._locks.setdefault(server_id, asyncio.Lock())

    def get(self, server_id: str) -> SavedMCP:
        server = self.servers.get(server_id)
        if server is None:
            raise GatewayError("mcp_server_not_found", "Unknown MCP server.", 404)
        return server

    @staticmethod
    def view(server: SavedMCP) -> MCPServerView:
        return MCPServerView(
            **server.config.model_dump(),
            id=server.id,
            header_names=sorted(server.headers),
            env_names=sorted(server.env),
            tools=server.tools,
            tool_count=len(server.tools),
        )

    def list(self) -> list[MCPServerView]:
        return [self.view(server) for server in self.servers.values()]

    def _import_candidates(self, bodies: list[CreateMCPServer]) -> list[SavedMCP]:
        candidates = [
            self._build(body.id, body.model_copy(update={"enabled": False})) for body in bodies
        ]
        if not 1 <= len(candidates) <= 20 or len({s.id for s in candidates}) != len(candidates):
            raise GatewayError("mcp_import_invalid", "Import 1–20 servers with unique IDs.", 422)
        views = [self.view(server).model_dump(mode="json") for server in candidates]
        if any(server.contains_secret(views) for server in candidates):
            raise GatewayError(
                "mcp_import_invalid",
                "Credential values cannot also appear in public server configuration fields.",
                422,
            )
        return candidates

    async def preview_import(
        self, bodies: list[CreateMCPServer]
    ) -> tuple[list[MCPServerView], list[str]]:
        candidates = self._import_candidates(bodies)
        async with self.service.configuration_lock:
            conflicts = [server.id for server in candidates if server.id in self.servers]
        return [self.view(server) for server in candidates], conflicts

    @staticmethod
    def _stored(server: SavedMCP) -> dict:
        return {
            "config": server.config.model_dump(mode="json"),
            "revision": server.revision,
            "tools": [tool.model_dump(mode="json") for tool in server.tools],
            "secrets": {
                key: {
                    name: secret.get_secret_value() for name, secret in getattr(server, key).items()
                }
                for key in ("headers", "env")
            },
        }

    async def import_servers(self, bodies: list[CreateMCPServer]) -> list[MCPServerView]:
        candidates = self._import_candidates(bodies)
        async with AsyncExitStack() as stack:
            # Match create/update lock ordering. A concurrent create may be discovering
            # tools while holding only its ID lock; wait for it before checking conflicts.
            for server_id in sorted(server.id for server in candidates):
                await stack.enter_async_context(self.lock(server_id))
            await stack.enter_async_context(self.service.configuration_lock)
            if any(server.id in self.servers for server in candidates):
                raise GatewayError(
                    "mcp_server_exists", "An imported MCP server ID already exists.", 409
                )

            async def commit():
                await self.repository.insert_mcp_configurations(
                    {server.id: self._stored(server) for server in candidates}
                )
                # Imported services have no discovered tools and remain disabled; no
                # connection, process or tool registration is needed for this commit.
                self.servers = {**self.servers, **{server.id: server for server in candidates}}

            task = asyncio.create_task(commit())
            cancelled = False
            while True:
                try:
                    await asyncio.shield(task)
                    break
                except asyncio.CancelledError:
                    cancelled = True
                    if task.done():
                        task.result()
                        break
            if cancelled:
                raise asyncio.CancelledError
        return [self.view(server) for server in candidates]

    def _build(self, server_id: str, body, previous: SavedMCP | None = None) -> SavedMCP:
        fields = previous.config.model_dump() if previous else {}
        fields.update(body.model_dump(exclude_unset=True, exclude={"id", "saved_server_id"}))
        try:
            config = MCPFields.model_validate(fields)
        except (ValueError, ValidationError):
            raise GatewayError("invalid_request", "Invalid MCP configuration.", 422) from None
        credentials = {}
        for key in ("headers", "env"):
            credentials[key] = (
                (getattr(body, key) or {})
                if key in body.model_fields_set
                else dict(getattr(previous, key))
                if previous
                else {}
            )
        credentials["headers" if config.transport == "stdio" else "env"] = {}
        return SavedMCP(server_id, config, uuid4().hex, **credentials)

    def _registrations(self, server: SavedMCP) -> list[ExternalTool]:
        result = []
        for tool in server.tools if server.config.enabled else []:

            async def invoke(arguments: dict, remote_name=tool.remote_name):
                value = await self.client.call(server.connection(), remote_name, arguments)
                return ExternalToolResult(
                    content=server.redact_result(value.content), is_error=value.is_error
                )

            result.append(
                ExternalTool(
                    name=tool.name,
                    description=tool.description,
                    parameters=tool.parameters,
                    handler=invoke,
                    timeout_seconds=server.config.timeout_seconds,
                    version=server.revision,
                )
            )
        return result

    async def load(self) -> None:
        for value in await self.repository.mcp_configurations():
            server = SavedMCP(
                value["id"],
                MCPFields.model_validate(value["config"]),
                value["revision"],
                tools=[MCPToolView.model_validate(tool) for tool in value["tools"]],
                **{
                    key: {name: SecretStr(secret) for name, secret in value["secrets"][key].items()}
                    for key in ("headers", "env")
                },
            )
            self.tools.replace_external(server.id, self._registrations(server))
            self.servers[server.id] = server

    async def _discover(self, server: SavedMCP) -> SavedMCP:
        try:
            async with asyncio.timeout(server.config.timeout_seconds):
                discovered: list[MCPTool] = await self.client.discover(server.connection())
            views = []
            names = set()
            if len(discovered) > 512:
                raise ValueError("Too many tools")
            for tool in discovered:
                if not tool.name or tool.name in names:
                    raise ValueError("Invalid tool names")
                names.add(tool.name)
                declaration = [tool.name, tool.description, tool.input_schema]
                json.dumps(declaration, allow_nan=False)
                if server.contains_secret(declaration):
                    raise ValueError("Credentials in tool declaration")
                digest = hashlib.sha256(f"{server.id}\0{tool.name}".encode()).hexdigest()[:16]
                readable_name = re.sub(r"[^a-zA-Z0-9_-]", "_", tool.name)[:16] or "tool"
                views.append(
                    MCPToolView(
                        name=f"mcp_{server.id[:16]}_{readable_name}_{digest}",
                        remote_name=tool.name,
                        description=tool.description,
                        parameters=tool.input_schema,
                    )
                )
            updated = SavedMCP(
                server.id, server.config, server.revision, views, server.headers, server.env
            )
            # Validate schemas before persisting even when a server is currently disabled.
            for tool in views:
                ExternalTool(
                    name=tool.name,
                    description=tool.description,
                    parameters=tool.parameters,
                    handler=self._validation_handler,
                    version=server.revision,
                )
            return updated
        except GatewayError:
            raise
        except TimeoutError:
            raise GatewayError("mcp_timeout", "The MCP operation timed out.", 504, True) from None
        except (ValueError, TypeError, SchemaError):
            raise GatewayError(
                "mcp_protocol_error", "The MCP server returned invalid tools.", 502
            ) from None
        except Exception:
            raise GatewayError(
                "mcp_connection_error", "Cannot connect to the MCP server.", 502, True
            ) from None

    @staticmethod
    async def _validation_handler(arguments: dict) -> ExternalToolResult:
        raise RuntimeError("Validation-only handler")

    async def _unused(self, previous: SavedMCP | None) -> None:
        await self.repository.check_mcp_unused(
            [tool.name for tool in previous.tools] if previous else []
        )

    async def _commit(
        self, server_id: str, updated: SavedMCP | None, previous: SavedMCP | None
    ) -> None:
        registrations = self._registrations(updated) if updated else []
        existing_names = {tool.name for tool in self.tools.list_definitions()}
        existing_names.difference_update(self.tools.external_names(server_id))
        if any(tool.name in existing_names for tool in registrations):
            raise GatewayError(
                "mcp_tool_conflict", "MCP tool names conflict with registered tools.", 409
            )

        async def commit():
            # Caller holds the same lock as Run submission. No new execution can
            # bind to this server while its old session and catalog are replaced.
            await self.client.disconnect(server_id)
            value = None
            if updated:
                value = self._stored(updated)
            await self.repository.save_mcp_configuration(
                server_id, value, [tool.name for tool in previous.tools] if previous else []
            )
            self.tools.replace_external(server_id, registrations)
            catalog = dict(self.servers)
            if updated:
                catalog[server_id] = updated
            else:
                catalog.pop(server_id, None)
            self.servers = catalog

        task = asyncio.create_task(commit())
        cancelled = False
        while True:
            try:
                await asyncio.shield(task)
                break
            except asyncio.CancelledError:
                cancelled = True
                if task.done():
                    task.result()
                    break
        if cancelled:
            raise asyncio.CancelledError

    async def create(self, body: CreateMCPServer) -> MCPServerView:
        async with self.lock(body.id):
            async with self.service.configuration_lock:
                if body.id in self.servers:
                    raise GatewayError(
                        "mcp_server_exists", "This MCP server ID already exists.", 409
                    )
                updated = self._build(body.id, body)
            if updated.config.enabled:
                updated = await self._discover(updated)
            async with self.service.configuration_lock:
                await self._commit(body.id, updated, None)
            return self.view(updated)

    async def update(self, server_id: str, body: UpdateMCPServer) -> MCPServerView:
        async with self.lock(server_id):
            async with self.service.configuration_lock:
                previous = self.get(server_id)
                await self._unused(previous)
                updated = self._build(server_id, body, previous)
            if updated.config.enabled:
                updated = await self._discover(updated)
            elif updated.config == previous.config.model_copy(update={"enabled": False}) and (
                updated.headers == previous.headers and updated.env == previous.env
            ):
                updated = SavedMCP(
                    updated.id,
                    updated.config,
                    updated.revision,
                    previous.tools,
                    updated.headers,
                    updated.env,
                )
            async with self.service.configuration_lock:
                await self._unused(previous)
                await self._commit(server_id, updated, previous)
            return self.view(updated)

    async def refresh(self, server_id: str) -> MCPServerView:
        async with self.lock(server_id):
            async with self.service.configuration_lock:
                previous = self.get(server_id)
                await self._unused(previous)
                candidate = SavedMCP(
                    previous.id,
                    previous.config,
                    uuid4().hex,
                    headers=previous.headers,
                    env=previous.env,
                )
            updated = await self._discover(candidate)
            async with self.service.configuration_lock:
                await self._unused(previous)
                await self._commit(server_id, updated, previous)
            return self.view(updated)

    async def delete(self, server_id: str) -> MCPDeleted:
        async with self.lock(server_id), self.service.configuration_lock:
            previous = self.get(server_id)
            await self._unused(previous)
            await self._commit(server_id, None, previous)
            return MCPDeleted(id=server_id)

    async def test(self, body: TestMCPServer) -> MCPTestResult:
        async with self.service.configuration_lock:
            previous = self.get(body.saved_server_id) if body.saved_server_id else None
            candidate = self._build(body.saved_server_id or "test", body, previous)
        started = monotonic()
        discovered = await self._discover(candidate)
        return MCPTestResult(
            latency_ms=max(0, int((monotonic() - started) * 1000)), tools=discovered.tools
        )


async def check_mcp_request(request: Request) -> None:
    check_origin(request)
    await check_configuration_request(request)


router = APIRouter(
    prefix="/api/mcp-servers",
    tags=["MCP management"],
    dependencies=[Depends(check_mcp_request)],
)
errors = {status: {"model": ErrorResponse} for status in (403, 404, 409, 415, 422, 500, 502, 504)}


def store(request: Request) -> MCPConfigurationStore:
    return request.app.state.mcp_configurations


def envelope(request: Request, value):
    return {"request_id": request.state.request_id, "data": value}


@router.get("", response_model=ApiResponse[list[MCPServerView]], responses=errors)
async def list_servers(request: Request):
    return envelope(request, store(request).list())


@router.post("", status_code=201, response_model=ApiResponse[MCPServerView], responses=errors)
async def create_server(body: CreateMCPServer, request: Request):
    return envelope(request, await store(request).create(body))


@router.post("/test", response_model=ApiResponse[MCPTestResult], responses=errors)
async def test_server(body: TestMCPServer, request: Request):
    return envelope(request, await store(request).test(body))


@router.patch("/{server_id}", response_model=ApiResponse[MCPServerView], responses=errors)
async def update_server(server_id: str, body: UpdateMCPServer, request: Request):
    return envelope(request, await store(request).update(server_id, body))


@router.delete("/{server_id}", response_model=ApiResponse[MCPDeleted], responses=errors)
async def delete_server(server_id: str, request: Request):
    return envelope(request, await store(request).delete(server_id))


@router.post("/{server_id}/refresh", response_model=ApiResponse[MCPServerView], responses=errors)
async def refresh_server(server_id: str, request: Request):
    return envelope(request, await store(request).refresh(server_id))


@router.get("/{server_id}/tools", response_model=ApiResponse[list[MCPToolView]], responses=errors)
async def list_server_tools(server_id: str, request: Request):
    return envelope(request, store(request).get(server_id).tools)
