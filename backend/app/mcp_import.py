"""Strict, credential-safe import of pasted MCP JSON; imported servers remain disabled."""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass

from fastapi import APIRouter, Depends, Request
from pydantic import ValidationError

from app.contracts import ApiResponse, ContractModel, ErrorResponse
from app.errors import GatewayError
from app.mcp_settings import (
    SERVER_ID,
    CreateMCPServer,
    MCPServerView,
    check_mcp_request,
    envelope,
    store,
)

MAX_CONFIGURATION_BYTES = 256 * 1024
MAX_REQUEST_BYTES = MAX_CONFIGURATION_BYTES * 6 + 1024
MAX_IMPORT_SERVERS = 20
FIELDS = {
    "id",
    "name",
    "type",
    "transport",
    "command",
    "args",
    "env",
    "url",
    "headers",
    "timeout_seconds",
    "enabled",
    "disabled",
}
TRANSPORTS = {
    "stdio": "stdio",
    "http": "streamable_http",
    "streamable_http": "streamable_http",
    "streamable-http": "streamable_http",
    "sse": "sse",
}
DISABLED_WARNING = "Imported servers are saved disabled. Test and enable them separately."
MANAGED_HEADERS_WARNING = (
    "standard HTTP negotiation headers were omitted; the MCP client sets them automatically."
)


def normalize_http_headers(fields: dict) -> bool:
    """Accept redundant SDK defaults without permitting transport-header overrides."""
    headers = fields.get("headers")
    if (
        not isinstance(headers, dict)
        or len(headers) > 100
        or len({key.lower() for key in headers}) != len(headers)
    ):
        return False  # Preserve invalid input for the regular credential validator.
    defaults = {
        "accept": {"application/json", "text/event-stream"},
        "content-type": {"application/json"},
    }
    omitted = {
        key
        for key, value in headers.items()
        if key.lower() in defaults
        and isinstance(value, str)
        and not any(ord(char) < 32 or ord(char) == 127 for char in value)
        and {part.strip().lower() for part in value.split(",")} == defaults[key.lower()]
    }
    if omitted:
        fields["headers"] = {key: value for key, value in headers.items() if key not in omitted}
    return bool(omitted)


def invalid(message: str = "The MCP import must contain valid JSON configuration.") -> GatewayError:
    return GatewayError("mcp_import_invalid", message, 422)


def too_large() -> GatewayError:
    return GatewayError(
        "mcp_import_too_large", "The MCP configuration must not exceed 256 KiB.", 413
    )


def _object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _constant(value: str):
    raise ValueError("Non-finite JSON number")


def _json(source: str, *, depth: int = 16) -> object:
    try:
        source.encode("utf-8")
        parsed = json.loads(source, object_pairs_hook=_object, parse_constant=_constant)
        nodes = 0

        def check(value, level):
            nonlocal nodes
            nodes += 1
            if level > depth or nodes > 20000:
                raise ValueError("JSON is too complex")
            if isinstance(value, str):
                value.encode("utf-8")
                if "\x00" in value:
                    raise ValueError("Invalid Unicode text")
            elif isinstance(value, float) and not math.isfinite(value):
                raise ValueError("Non-finite JSON number")
            elif isinstance(value, dict):
                for key, item in value.items():
                    check(key, level + 1)
                    check(item, level + 1)
            elif isinstance(value, list):
                for item in value:
                    check(item, level + 1)

        check(parsed, 0)
        return parsed
    except (UnicodeError, ValueError, RecursionError):
        raise invalid(
            "Use valid UTF-8 JSON without duplicate keys, non-finite numbers or excessive nesting."
        ) from None


def _variables(value: object) -> bool:
    if isinstance(value, str):
        return "${" in value
    if isinstance(value, dict):
        return any(_variables(key) or _variables(item) for key, item in value.items())
    if isinstance(value, list):
        return any(_variables(item) for item in value)
    return False


@dataclass(frozen=True)
class ParsedImport:
    servers: list[CreateMCPServer]
    warnings: list[str]


def parse_configuration(source: str) -> ParsedImport:
    if not isinstance(source, str):
        raise invalid("The configuration field must be a JSON string.")
    try:
        length = len(source.encode("utf-8"))
    except UnicodeError:
        raise invalid("The configuration must contain valid Unicode text.") from None
    if length > MAX_CONFIGURATION_BYTES:
        raise too_large()
    document = _json(source)
    if not isinstance(document, dict) or not document:
        raise invalid("Provide an MCP server object, server map, or mcpServers object.")
    if "mcpServers" in document:
        if set(document) != {"mcpServers"} or not isinstance(document["mcpServers"], dict):
            raise invalid("The mcpServers wrapper must contain only a server map.")
        entries = list(document["mcpServers"].items())
    elif all(isinstance(value, dict) for value in document.values()):
        entries = list(document.items())
    else:
        entries = [(None, document)]
    if not 1 <= len(entries) <= MAX_IMPORT_SERVERS:
        raise invalid("Import between 1 and 20 MCP servers at a time.")

    servers = []
    warnings = [DISABLED_WARNING]
    ids = set()
    for index, (map_key, raw) in enumerate(entries, 1):
        prefix = f"Server {index}: "
        if not isinstance(raw, dict):
            raise invalid(prefix + "each server must be a JSON object.")
        if set(raw) - FIELDS:
            raise invalid(
                prefix + "unsupported configuration fields; cwd and OAuth are unsupported."
            )
        if _variables(raw) or _variables(map_key):
            raise invalid(prefix + "variable placeholders are unsupported; provide literal values.")
        for flag in ("enabled", "disabled"):
            if flag in raw and not isinstance(raw[flag], bool):
                raise invalid(prefix + "enabled and disabled must be JSON booleans.")
        if "id" in raw:
            server_id = raw["id"]
            if not isinstance(server_id, str) or not re.fullmatch(SERVER_ID, server_id):
                raise invalid(
                    prefix + "id must be 1–32 ASCII letters, digits, underscores or hyphens."
                )
        else:
            identifier = map_key if map_key is not None else raw.get("name")
            if not isinstance(identifier, str) or not identifier.strip():
                raise invalid(prefix + "a single server must have an id or name.")
            server_id = identifier
            if not re.fullmatch(SERVER_ID, server_id):
                server_id = "mcp-" + hashlib.sha256(identifier.encode()).hexdigest()[:12]
                warnings.append(prefix + "a stable server ID was generated from its name.")
        if server_id in ids:
            raise invalid(prefix + "multiple entries resolve to the same server ID.")
        ids.add(server_id)
        name = raw.get("name", map_key if map_key is not None else server_id)

        transports = []
        for field in ("type", "transport"):
            if field in raw:
                value = raw[field]
                normalized = (
                    TRANSPORTS.get(value.lower().strip()) if isinstance(value, str) else None
                )
                if normalized is None:
                    raise invalid(
                        prefix + "type/transport must be stdio, http, streamable_http or sse."
                    )
                transports.append(normalized)
        if len(set(transports)) > 1:
            raise invalid(prefix + "type and transport disagree.")
        if "command" in raw and "url" in raw:
            raise invalid(prefix + "command and url cannot be combined.")
        transport = (
            transports[0] if transports else "stdio" if "command" in raw else "streamable_http"
        )
        if transport == "stdio":
            if "command" not in raw or {"url", "headers"}.intersection(raw):
                raise invalid(
                    prefix + "stdio requires command and supports env, not url or headers."
                )
        elif "url" not in raw or {"command", "args", "env"}.intersection(raw):
            raise invalid(
                prefix + "HTTP/SSE requires url and supports headers, not command, args or env."
            )
        fields = {
            key: value
            for key, value in raw.items()
            if key not in {"id", "name", "type", "transport", "enabled", "disabled"}
        }
        fields.update(id=server_id, name=name, transport=transport, enabled=False)
        if transport == "streamable_http" and normalize_http_headers(fields):
            warnings.append(prefix + MANAGED_HEADERS_WARNING)
        try:
            servers.append(CreateMCPServer.model_validate(fields))
        except ValidationError as exc:
            # Only known root field names are safe to expose. Nested keys and values may be secrets.
            invalid_fields = sorted(
                {
                    item["loc"][0]
                    for item in exc.errors(include_input=False)
                    if item["loc"] and item["loc"][0] in FIELDS
                }
            )
            suffix = ", ".join(invalid_fields) if invalid_fields else "endpoint or parameters"
            raise invalid(prefix + "invalid " + suffix + ".") from None
    return ParsedImport(servers, warnings)


class ImportPreview(ContractModel):
    servers: list[MCPServerView]
    conflicts: list[str]
    warnings: list[str]


class ImportResult(ContractModel):
    servers: list[MCPServerView]
    warnings: list[str]


async def configuration_body(request: Request) -> str:
    # A JSON string can escape each source character into six bytes. Cap the request
    # before JSON parsing, then enforce the smaller UTF-8 configuration limit.
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            length = int(declared)
            if length < 0:
                raise ValueError
        except ValueError:
            raise invalid("Invalid import request length.") from None
        if length > MAX_REQUEST_BYTES:
            raise too_large()
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_REQUEST_BYTES:
            raise too_large()
        body.extend(chunk)
    try:
        document = _json(body.decode("utf-8"), depth=2)
    except UnicodeError:
        raise invalid("The import request must use UTF-8 JSON.") from None
    if not isinstance(document, dict) or set(document) != {"configuration"}:
        raise invalid("Provide exactly one configuration string in the request body.")
    if not isinstance(document["configuration"], str):
        raise invalid("The configuration field must be a JSON string.")
    return document["configuration"]


router = APIRouter(
    prefix="/api/mcp-servers/import",
    tags=["MCP management"],
    dependencies=[Depends(check_mcp_request)],
)
errors = {status: {"model": ErrorResponse} for status in (403, 409, 413, 415, 422, 500, 503)}
request_schema = {
    "requestBody": {
        "required": True,
        "content": {
            "application/json": {
                "schema": {
                    "type": "object",
                    "required": ["configuration"],
                    "additionalProperties": False,
                    "properties": {
                        "configuration": {
                            "type": "string",
                            "description": "MCP JSON, up to 256 KiB UTF-8.",
                        }
                    },
                }
            }
        },
    }
}


@router.post(
    "/preview",
    response_model=ApiResponse[ImportPreview],
    responses=errors,
    openapi_extra=request_schema,
)
async def preview_import(request: Request):
    parsed = parse_configuration(await configuration_body(request))
    servers, conflicts = await store(request).preview_import(parsed.servers)
    return envelope(
        request, ImportPreview(servers=servers, conflicts=conflicts, warnings=parsed.warnings)
    )


@router.post(
    "",
    status_code=201,
    response_model=ApiResponse[ImportResult],
    responses=errors,
    openapi_extra=request_schema,
)
async def import_servers(request: Request):
    parsed = parse_configuration(await configuration_body(request))
    servers = await store(request).import_servers(parsed.servers)
    return envelope(request, ImportResult(servers=servers, warnings=parsed.warnings))
