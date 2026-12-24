import asyncio

import pytest

from app import tools
from app.contracts import ToolCallPart
from app.errors import GatewayError
from app.tools import ExternalTool, ExternalToolResult, ToolRegistry, default_tools


async def handler(arguments):
    return ExternalToolResult(str(arguments["value"]))


def external(**changes):
    return ExternalTool(
        **{
            "name": "remote",
            "description": "External tool",
            "parameters": {
                "type": "object",
                "properties": {"value": {"type": "integer"}},
                "required": ["value"],
                "additionalProperties": False,
            },
            "handler": handler,
            **changes,
        }
    )


async def test_external_schema_arguments_results_and_native_tools_coexist():
    registry = default_tools()
    registry.replace_external("server", [external()])
    prepared = await registry.prepare(
        ToolCallPart(id="call", name="remote", arguments={"value": 7}), ["remote"]
    )
    assert prepared.argument_values() == {"value": 7}
    assert (await registry.execute(prepared)).result.content == "7"
    assert {item.name for item in registry.list_definitions()} == {
        "echo",
        "list_files",
        "read_file",
        "search_text",
        "ocr_file",
        "remote",
    }
    for value in ("7", True):
        with pytest.raises(GatewayError) as error:
            await registry.prepare(
                ToolCallPart(id="bad", name="remote", arguments={"value": value}), ["remote"]
            )
        assert error.value.detail.code == "invalid_tool_arguments"
    registry.replace_external("server", [])
    assert registry.external_names("server") == []
    assert {item.name for item in registry.list_definitions()} == {
        "echo",
        "list_files",
        "read_file",
        "search_text",
        "ocr_file",
    }


def test_registry_replacement_is_atomic_and_does_not_overwrite_other_sources():
    registry = default_tools()
    registry.replace_external("server", [external()])
    before = registry.snapshot(["echo", "remote"])
    with pytest.raises(ValueError):
        registry.replace_external("server", [external(name="echo")])
    with pytest.raises(ValueError):
        registry.replace_external("other", [external()])
    assert registry.snapshot(["echo", "remote"]) == before


def test_schema_is_copied_and_external_references_are_rejected():
    parameters = {"type": "object", "properties": {"value": {"type": "integer"}}}
    tool = external(parameters=parameters)
    parameters["properties"]["value"]["type"] = "string"
    assert tool.definition().parameters["properties"]["value"]["type"] == "integer"
    with pytest.raises(ValueError):
        external(parameters={"type": "object", "$ref": "https://private.invalid/schema"})


async def test_remote_is_error_preserves_result_text_and_sets_tool_error():
    async def failed(_):
        return ExternalToolResult("The requested file was not found.", is_error=True)

    registry = ToolRegistry([external(handler=failed)])
    call = ToolCallPart(id="call", name="remote", arguments={"value": 1})
    result = await registry.execute(await registry.prepare(call, ["remote"]))
    assert result.result.is_error
    assert result.result.content == "The requested file was not found."
    assert result.error.code == "mcp_tool_error"


@pytest.mark.parametrize("cancel", [False, True])
async def test_expensive_schema_is_interruptible_and_worker_is_reaped(monkeypatch, cancel):
    monkeypatch.setattr(tools, "VALIDATION_TIMEOUT_SECONDS", 0.7)
    processes = []
    spawned = asyncio.Event()
    create_process = asyncio.create_subprocess_exec

    async def track(*args, **kwargs):
        process = await create_process(*args, **kwargs)
        processes.append(process)
        spawned.set()
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", track)
    schema = {
        "type": "object",
        "properties": {"value": {"type": "string", "pattern": "^(a+)+$"}},
    }
    registry = ToolRegistry([external(parameters=schema)])
    task = asyncio.create_task(
        registry.prepare(
            ToolCallPart(id="bad", name="remote", arguments={"value": "a" * 32 + "!"}),
            ["remote"],
        )
    )
    await asyncio.wait_for(spawned.wait(), 2)
    # A native tool and loop heartbeat remain available while validation burns CPU.
    for _ in range(5):
        await asyncio.sleep(0.01)
        assert not task.done()
    native = default_tools()
    assert (
        await native.prepare(
            ToolCallPart(id="ok", name="echo", arguments={"text": "responsive"}), ["echo"]
        )
    ).argument_values() == {"text": "responsive"}
    if cancel:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(GatewayError) as error:
            await asyncio.wait_for(task, 3)
        assert error.value.detail.code == "tool_validation_timeout"
    assert processes and all(p.returncode is not None for p in processes)


def test_schema_complexity_is_bounded_before_meta_validation():
    schema = {"type": "object"}
    for _ in range(40):
        schema = {"type": "object", "properties": {"nested": schema}}
    with pytest.raises(ValueError, match="complex"):
        external(parameters=schema)


async def test_external_argument_size_is_bounded_before_spawning(monkeypatch):
    monkeypatch.setattr(tools, "MAX_ARGUMENT_BYTES", 32)
    registry = ToolRegistry([external()])
    with pytest.raises(GatewayError) as error:
        await registry.prepare(
            ToolCallPart(id="bad", name="remote", arguments={"value": "x" * 64}), ["remote"]
        )
    assert error.value.detail.code == "invalid_tool_arguments"
