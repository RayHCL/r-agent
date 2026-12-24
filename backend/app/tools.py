"""Server-owned async tools: selection and validation are separate from execution."""

import asyncio
import inspect
import json
import math
import re
import sys
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import ValidationError

from app.contracts import (
    ContractModel,
    ErrorDetail,
    ToolCallPart,
    ToolDefinition,
    ToolResultPart,
)
from app.errors import GatewayError
from app.tool_context import ToolContext

MAX_TOOL_OUTPUT_BYTES = 64 * 1024
MAX_SCHEMA_BYTES = 64 * 1024
MAX_ARGUMENT_BYTES = 1024 * 1024
VALIDATION_TIMEOUT_SECONDS = 2


@dataclass(frozen=True, slots=True)
class ToolOutput:
    """Structured native tool result; data must be JSON-serializable and bounded."""

    data: dict
    truncated: bool = False


class ToolFailure(Exception):
    """An explicitly public error from a trusted tool; never wrap raw exception text."""

    def __init__(self, code: str, message: str, retryable: bool = False):
        if not isinstance(code, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code):
            raise ValueError("Invalid public tool error code")
        if not isinstance(message, str) or not 1 <= len(message) <= 512:
            raise ValueError("Invalid public tool error message")
        message.encode("utf-8")
        if not isinstance(retryable, bool):
            raise TypeError("retryable must be a boolean")
        self.detail = ErrorDetail(code=code, message=message, retryable=retryable)
        super().__init__(message)

    @property
    def code(self) -> str:
        return self.detail.code


ToolHandler = (
    Callable[[ContractModel], Awaitable[str | ToolOutput]]
    | Callable[[ContractModel, ToolContext], Awaitable[str | ToolOutput]]
)


def _json_result(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def validate_tool_schema(schema: dict) -> None:
    """Validate schemas locally; external references must never trigger network I/O."""
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise ValueError("Tool parameters must be an object JSON Schema")
    nodes = 0

    def check(value, depth=0):
        nonlocal nodes
        nodes += 1
        if depth > 32 or nodes > 4096:
            raise ValueError("Tool schema is too complex")
        if isinstance(value, dict):
            for key, child in value.items():
                if key in {"$ref", "$dynamicRef"} and (
                    not isinstance(child, str) or not child.startswith("#")
                ):
                    raise ValueError("External schema references are unsupported")
                check(child, depth + 1)
        elif isinstance(value, list):
            for child in value:
                check(child, depth + 1)

    check(schema)
    if len(_json_result(schema).encode("utf-8")) > MAX_SCHEMA_BYTES:
        raise ValueError("Tool schema is too large")
    Draft202012Validator.check_schema(schema)


async def _validate_external_arguments(tool: "ExternalTool", arguments: dict) -> None:
    encoded = _json_result(arguments).encode("utf-8")
    if len(encoded) > MAX_ARGUMENT_BYTES:
        raise ValueError("Tool arguments are too large")
    payload = b"[" + _json_result(tool.parameters).encode("utf-8") + b"," + encoded + b"]"
    process = None
    try:
        async with asyncio.timeout(VALIDATION_TIMEOUT_SECONDS):
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-I",
                str(Path(__file__).with_name("schema_validator_worker.py")),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await process.communicate(payload)
        if process.returncode == 1:
            raise ValueError("Tool arguments do not match schema")
        if process.returncode != 0:
            raise GatewayError("tool_validation_unavailable", "Tool validation failed.", 503)
    except TimeoutError:
        raise GatewayError(
            "tool_validation_timeout", "Tool argument validation timed out.", 422
        ) from None
    except OSError:
        raise GatewayError(
            "tool_validation_unavailable", "Tool validation is unavailable.", 503
        ) from None
    finally:
        if process is not None and process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()


@dataclass(frozen=True, slots=True)
class ExternalToolResult:
    content: str
    is_error: bool = False


@dataclass(frozen=True, slots=True)
class ExternalTool:
    name: str
    description: str
    parameters: dict
    handler: Callable[[dict], Awaitable[ExternalToolResult]]
    timeout_seconds: float = 30
    version: str = "1"

    def __post_init__(self) -> None:
        if not isinstance(self.version, str) or not self.version:
            raise ValueError("Tool version must be a non-empty string")
        if not (
            inspect.iscoroutinefunction(self.handler)
            or (callable(self.handler) and inspect.iscoroutinefunction(type(self.handler).__call__))
        ):
            raise TypeError("Tool handler must be async")
        if (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, (int, float))
            or not math.isfinite(self.timeout_seconds)
            or self.timeout_seconds <= 0
        ):
            raise ValueError("Tool timeout must be a positive finite number")
        validate_tool_schema(self.parameters)
        object.__setattr__(self, "parameters", deepcopy(self.parameters))
        self.definition()

    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name, description=self.description, parameters=deepcopy(self.parameters)
        )


@dataclass(frozen=True, slots=True)
class RegisteredTool:
    name: str
    description: str
    input_model: type[ContractModel]
    handler: ToolHandler
    timeout_seconds: float = 30
    version: str = "1"
    requires_context: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.requires_context, bool):
            raise TypeError("requires_context must be a boolean")
        if not isinstance(self.version, str) or not self.version:
            raise ValueError("Tool version must be a non-empty string")
        if not isinstance(self.input_model, type) or not issubclass(
            self.input_model, ContractModel
        ):
            raise TypeError("Tool input_model must inherit ContractModel")
        if self.input_model.model_config.get("extra") != "forbid":
            raise ValueError("Tool input_model must forbid unknown fields")
        if not (
            inspect.iscoroutinefunction(self.handler)
            or (callable(self.handler) and inspect.iscoroutinefunction(type(self.handler).__call__))
        ):
            raise TypeError("Tool handler must be async")
        if (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, (int, float))
            or not math.isfinite(self.timeout_seconds)
            or self.timeout_seconds <= 0
        ):
            raise ValueError("Tool timeout must be a positive finite number")
        # Validate the public declaration during registration, before accepting runs.
        self.definition()

    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=self.description,
            parameters=self.input_model.model_json_schema(),
        )


@dataclass(frozen=True, slots=True)
class PreparedToolCall:
    call: ToolCallPart
    tool: RegisteredTool | ExternalTool
    arguments: ContractModel | dict

    def argument_values(self) -> dict:
        if isinstance(self.arguments, ContractModel):
            return self.arguments.model_dump(mode="json")
        return deepcopy(self.arguments)


@dataclass(frozen=True, slots=True)
class ToolExecutionResult:
    result: ToolResultPart
    error: ErrorDetail | None
    duration_ms: int


class ToolRegistry:
    def __init__(self, tools: list[RegisteredTool | ExternalTool] | None = None) -> None:
        self._tools: dict[str, RegisteredTool | ExternalTool] = {}
        self._external_sources: dict[str, set[str]] = {}
        self._validation_slots = asyncio.Semaphore(4)
        for tool in tools or []:
            if tool.name in self._tools:
                raise ValueError("Registered tool names must be unique")
            self._tools[tool.name] = tool

    def external_names(self, source_id: str) -> list[str]:
        return sorted(self._external_sources.get(source_id, set()))

    def replace_external(self, source_id: str, tools: list[ExternalTool]) -> None:
        """Replace one source atomically; callers serialize changes against Run submission."""
        previous = self._external_sources.get(source_id, set())
        names = [tool.name for tool in tools]
        if len(set(names)) != len(names) or any(
            name in self._tools and name not in previous for name in names
        ):
            raise ValueError("Registered tool names must be unique")
        if any(not isinstance(tool, ExternalTool) for tool in tools):
            raise TypeError("Only external tools can be replaced")
        updated = {name: tool for name, tool in self._tools.items() if name not in previous}
        updated.update({tool.name: tool for tool in tools})
        self._tools = updated
        self._external_sources[source_id] = set(names)

    def definitions(self, names: list[str]) -> list[ToolDefinition]:
        if len(names) != len(set(names)) or any(name not in self._tools for name in names):
            raise GatewayError("tool_not_found", "Choose unique registered tool names.", 422)
        return [self._tools[name].definition() for name in names]

    def list_definitions(self) -> list[ToolDefinition]:
        return [tool.definition() for tool in self._tools.values()]

    def requires_context(self, names: list[str]) -> bool:
        self.definitions(names)
        return any(
            isinstance(self._tools[name], RegisteredTool) and self._tools[name].requires_context
            for name in names
        )

    def snapshot(self, names: list[str]) -> list[dict]:
        self.definitions(names)
        return [
            {
                "definition": self._tools[name].definition().model_dump(mode="json"),
                "version": self._tools[name].version,
                "timeout_seconds": self._tools[name].timeout_seconds,
                **(
                    {"requires_context": True}
                    if isinstance(self._tools[name], RegisteredTool)
                    and self._tools[name].requires_context
                    else {}
                ),
            }
            for name in names
        ]

    async def prepare(self, call: ToolCallPart, allowed_names: list[str]) -> PreparedToolCall:
        tool = self._tools.get(call.name)
        if tool is None or call.name not in allowed_names:
            raise GatewayError("tool_not_allowed", "The requested tool is not allowed.", 422)
        try:
            if isinstance(tool, ExternalTool):
                async with self._validation_slots:
                    await _validate_external_arguments(tool, call.arguments)
                arguments = deepcopy(call.arguments)
            else:
                arguments = tool.input_model.model_validate(call.arguments, strict=True)
        except (
            ValidationError,
            SchemaError,
            ValueError,
            TypeError,
        ) as exc:
            raise GatewayError(
                "invalid_tool_arguments", "Tool arguments do not match the registered schema.", 422
            ) from exc
        return PreparedToolCall(call=call, tool=tool, arguments=arguments)

    async def execute(
        self, prepared: PreparedToolCall, context: ToolContext | None = None
    ) -> ToolExecutionResult:
        started = monotonic()
        error: ErrorDetail | None = None
        content = ""
        contextual = isinstance(prepared.tool, RegisteredTool) and prepared.tool.requires_context
        structured = contextual
        timeout = asyncio.timeout(prepared.tool.timeout_seconds)
        try:
            async with timeout:
                if contextual:
                    if context is None:
                        raise ToolFailure(
                            "tool_context_required", "This tool requires an execution workspace."
                        )
                    if context.tool_call_id != prepared.call.id:
                        raise ToolFailure(
                            "tool_context_mismatch", "The tool execution context does not match."
                        )
                    context.check_cancelled()
                    value = await prepared.tool.handler(prepared.arguments, context)
                else:
                    value = await prepared.tool.handler(prepared.arguments)
                if (
                    isinstance(prepared.tool, ExternalTool)
                    and isinstance(value, ExternalToolResult)
                    and isinstance(value.content, str)
                    and isinstance(value.is_error, bool)
                ):
                    content = value.content
                    if value.is_error:
                        error = ErrorDetail(
                            code="mcp_tool_error", message="The MCP tool reported an error."
                        )
                elif isinstance(prepared.tool, RegisteredTool) and isinstance(value, ToolOutput):
                    structured = True
                    try:
                        if not isinstance(value.data, dict) or not isinstance(
                            value.truncated, bool
                        ):
                            raise ValueError("Invalid structured result")
                        content = _json_result(
                            {"ok": True, "data": value.data, "truncated": value.truncated}
                        )
                        size = len(content.encode("utf-8"))
                    except (ValueError, TypeError, UnicodeError, RecursionError):
                        raise ToolFailure(
                            "invalid_tool_result", "The tool returned an invalid result."
                        ) from None
                    if size > MAX_TOOL_OUTPUT_BYTES:
                        raise ToolFailure(
                            "tool_output_too_large", "The tool result exceeds its output limit."
                        )
                elif isinstance(prepared.tool, ExternalTool) or not isinstance(value, str):
                    error = ErrorDetail(
                        code="invalid_tool_result", message="The tool returned an invalid result."
                    )
                else:
                    content = value
        except asyncio.CancelledError:
            if contextual and context is not None:
                context.cancel()
            raise
        except ToolFailure as exc:
            error = exc.detail
            structured = True
        except TimeoutError:
            if contextual and context is not None:
                context.cancel()
            if timeout.expired():
                error = ErrorDetail(code="tool_timeout", message="Tool execution timed out.")
            else:
                error = ErrorDetail(code="tool_execution_error", message="Tool execution failed.")
        except GatewayError as exc:
            # MCP and Skill resource errors are sanitized at their handler boundary.
            error = (
                exc.detail
                if isinstance(prepared.tool, ExternalTool)
                else ErrorDetail(code="tool_execution_error", message="Tool execution failed.")
            )
        except Exception:
            # Never include exception text: a handler may expose credentials or private data.
            # Cancellation inherits BaseException and deliberately propagates to the run.
            error = ErrorDetail(code="tool_execution_error", message="Tool execution failed.")
        if error is not None and (structured or error.code != "mcp_tool_error"):
            content = (
                _json_result(
                    {
                        "ok": False,
                        "error": error.model_dump(mode="json", exclude={"details"}),
                        "truncated": False,
                    }
                )
                if structured
                else error.message
            )
        return ToolExecutionResult(
            result=ToolResultPart(
                tool_call_id=prepared.call.id, content=content, is_error=error is not None
            ),
            error=error,
            duration_ms=max(0, int((monotonic() - started) * 1000)),
        )


class EchoInput(ContractModel):
    text: str


async def _echo(arguments: EchoInput) -> str:
    return arguments.text


def default_tools(
    sandbox_backend=None,
    *,
    timeout_seconds: float = 80,
    ocr_enabled: bool = True,
    ocr_timeout_seconds: float = 180,
) -> ToolRegistry:
    """Built-in tools; file tools receive their workspace only from the Run context."""
    from app.ocr_tools import ocr_tool
    from app.sandbox_tools import sandbox_file_tools

    return ToolRegistry(
        [
            RegisteredTool(
                name="echo",
                description="Return the provided text unchanged.",
                input_model=EchoInput,
                handler=_echo,
            ),
            *sandbox_file_tools(sandbox_backend, timeout_seconds=timeout_seconds),
            *(
                [ocr_tool(sandbox_backend, timeout_seconds=ocr_timeout_seconds)]
                if ocr_enabled
                else []
            ),
        ]
    )
