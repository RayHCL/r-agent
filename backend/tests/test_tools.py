import asyncio

import pytest
from pydantic import ConfigDict

from app.contracts import ContractModel, ToolCallPart
from app.errors import GatewayError
from app.tools import RegisteredTool, ToolRegistry, default_tools


class Arguments(ContractModel):
    text: str
    repetitions: int = 1


async def repeat(arguments: Arguments) -> str:
    return arguments.text * arguments.repetitions


def tool(**kwargs):
    return RegisteredTool(
        **{
            "name": "repeat",
            "description": "Repeat some text.",
            "input_model": Arguments,
            "handler": repeat,
            **kwargs,
        }
    )


def call(arguments=None, name="repeat"):
    return ToolCallPart(id="call_1", name=name, arguments=arguments or {"text": "你好"})


def test_declarations_are_generated_from_input_schema_and_selection_is_ordered():
    registry = ToolRegistry([tool(), tool(name="second")])
    definitions = registry.definitions(["second", "repeat"])
    assert [item.name for item in definitions] == ["second", "repeat"]
    assert definitions[0].parameters["additionalProperties"] is False
    assert definitions[0].parameters["properties"]["text"]["type"] == "string"
    assert definitions[0].parameters["required"] == ["text"]
    assert [item.name for item in registry.list_definitions()] == ["repeat", "second"]
    assert ToolRegistry().list_definitions() == []


@pytest.mark.parametrize("names", [["missing"], ["repeat", "repeat"]])
def test_invalid_selections_are_rejected(names):
    with pytest.raises(GatewayError) as error:
        ToolRegistry([tool()]).definitions(names)
    assert error.value.detail.code == "tool_not_found"
    assert error.value.status_code == 422


def test_duplicate_registrations_fail_at_setup():
    with pytest.raises(ValueError, match="unique"):
        ToolRegistry([tool(), tool()])


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan"), True, "30"])
def test_invalid_timeouts_fail_at_setup(timeout):
    with pytest.raises(ValueError, match="positive finite"):
        tool(timeout_seconds=timeout)


def test_sync_handlers_and_permissive_argument_models_are_rejected():
    with pytest.raises(TypeError, match="async"):
        tool(handler=lambda _: "should never run")

    class Permissive(ContractModel):
        model_config = ConfigDict(extra="ignore")
        text: str

    with pytest.raises(ValueError, match="forbid"):
        tool(input_model=Permissive)
    with pytest.raises(TypeError, match="ContractModel"):
        tool(input_model=dict)


@pytest.mark.parametrize(
    "arguments",
    [{"text": 123}, {"text": "hi", "extra": "SECRET"}, {"text": "hi", "repetitions": "2"}],
)
async def test_prepare_rejects_invalid_arguments_without_running_handler(arguments):
    called = False

    async def handler(_):
        nonlocal called
        called = True
        return "result"

    registry = ToolRegistry([tool(handler=handler)])
    with pytest.raises(GatewayError) as error:
        await registry.prepare(call(arguments), ["repeat"])
    assert error.value.detail.code == "invalid_tool_arguments"
    assert "SECRET" not in str(error.value)
    assert not called


async def test_prepare_does_not_execute_valid_call_and_preserves_typed_arguments():
    registry = ToolRegistry([tool()])
    original = call()
    prepared = await registry.prepare(original, ["repeat"])
    assert prepared.call is original
    assert isinstance(prepared.arguments, Arguments)
    assert prepared.arguments.repetitions == 1


@pytest.mark.parametrize("name,allowed", [("repeat", []), ("missing", ["missing"])])
async def test_unselected_or_unregistered_tools_cannot_be_prepared(name, allowed):
    registry = ToolRegistry([tool()])
    with pytest.raises(GatewayError) as error:
        await registry.prepare(call(name=name), allowed)
    assert error.value.detail.code == "tool_not_allowed"


async def test_execute_success_and_default_echo():
    registry = ToolRegistry([tool()])
    result = await registry.execute(
        await registry.prepare(call({"text": "hello", "repetitions": 2}), ["repeat"])
    )
    assert result.result.content == "hellohello"
    assert result.result.tool_call_id == "call_1"
    assert result.result.is_error is False
    assert result.error is None
    assert result.duration_ms >= 0

    echo = default_tools()
    output = await echo.execute(await echo.prepare(call(name="echo"), ["echo"]))
    assert output.result.content == "你好"


async def test_handler_exception_returns_sanitized_failure():
    async def handler(_):
        raise RuntimeError("SECRET")

    registry = ToolRegistry([tool(handler=handler)])
    result = await registry.execute(await registry.prepare(call(), ["repeat"]))
    assert result.result.is_error
    assert result.error.code == "tool_execution_error"
    assert "SECRET" not in str(result)


async def test_non_string_result_is_a_sanitized_failure():
    async def handler(_):
        return {"SECRET": "result"}

    registry = ToolRegistry([tool(handler=handler)])
    result = await registry.execute(await registry.prepare(call(), ["repeat"]))
    assert result.result.is_error
    assert result.error.code == "invalid_tool_result"
    assert "SECRET" not in str(result)


async def test_timeout_cancels_handler_and_returns_failure():
    stopped = asyncio.Event()

    async def handler(_):
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    registry = ToolRegistry([tool(handler=handler, timeout_seconds=0.01)])
    result = await registry.execute(await registry.prepare(call(), ["repeat"]))
    assert stopped.is_set()
    assert result.result.is_error
    assert result.error.code == "tool_timeout"
    assert result.error.retryable is False


async def test_caller_cancellation_propagates_and_cleans_up_handler():
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def handler(_):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    registry = ToolRegistry([tool(handler=handler)])
    task = asyncio.create_task(registry.execute(await registry.prepare(call(), ["repeat"])))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stopped.is_set()
