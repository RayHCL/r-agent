import asyncio
import json
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from app.contracts import ContractModel, ToolCallPart
from app.errors import GatewayError
from app.tool_context import ToolContext
from app.tools import RegisteredTool, ToolFailure, ToolOutput, ToolRegistry


class Input(ContractModel):
    text: str


def context(tmp_path, call_id="call-1"):
    return ToolContext("local", "session-1", "run-1", call_id, tmp_path)


async def prepare(handler, **changes):
    tool = RegisteredTool(
        name="contextual",
        description="An example contextual tool.",
        input_model=Input,
        handler=handler,
        requires_context=True,
        **changes,
    )
    registry = ToolRegistry([tool])
    call = await registry.prepare(
        ToolCallPart(id="call-1", name="contextual", arguments={"text": "hello"}), [tool.name]
    )
    return registry, call


def test_context_is_immutable_and_cancellation_is_per_call(tmp_path):
    first = context(tmp_path)
    second = context(tmp_path, "call-2")
    with pytest.raises(FrozenInstanceError):
        first.workspace_root = Path("/")
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        first.check_cancelled()
    second.check_cancelled()
    with pytest.raises(ValueError, match="absolute"):
        context(Path("relative"))


async def test_context_is_separate_from_model_arguments_and_snapshot_captures_requirement(tmp_path):
    received = []

    async def handler(arguments, execution_context):
        received.append((arguments, execution_context))
        return ToolOutput({"content": arguments.text, "next_offset": 5}, truncated=True)

    registry, call = await prepare(handler)
    ctx = context(tmp_path)
    result = await registry.execute(call, ctx)
    assert received == [(Input(text="hello"), ctx)]
    assert json.loads(result.result.content) == {
        "ok": True,
        "data": {"content": "hello", "next_offset": 5},
        "truncated": True,
    }
    assert not result.result.is_error and result.error is None
    assert registry.requires_context(["contextual"])
    assert registry.snapshot(["contextual"])[0]["requires_context"] is True
    schema = registry.definitions(["contextual"])[0].parameters
    assert set(schema["properties"]) == {"text"}
    assert "workspace_root" not in result.result.content
    with pytest.raises(GatewayError, match="schema"):
        await registry.prepare(
            ToolCallPart(
                id="call-1", name="contextual", arguments={"text": "hello", "workspace_root": "/"}
            ),
            ["contextual"],
        )


@pytest.mark.parametrize("missing", [True, False])
async def test_missing_or_wrong_call_context_never_runs_handler(tmp_path, missing):
    invoked = False

    async def handler(arguments, ctx):
        nonlocal invoked
        invoked = True

    registry, call = await prepare(handler)
    result = await registry.execute(call, None if missing else context(tmp_path, "wrong-call"))
    code = "tool_context_required" if missing else "tool_context_mismatch"
    assert not invoked
    assert result.result.is_error and result.error.code == code
    assert json.loads(result.result.content)["error"]["code"] == code


async def test_safe_tool_failure_reaches_model_and_sse_consistently(tmp_path):
    async def handler(arguments, ctx):
        raise ToolFailure("content_conflict", "The file changed; read it again.", retryable=True)

    registry, call = await prepare(handler)
    result = await registry.execute(call, context(tmp_path))
    body = json.loads(result.result.content)
    assert body["ok"] is False and body["truncated"] is False
    assert body["error"] == {
        "code": result.error.code,
        "message": result.error.message,
        "retryable": result.error.retryable,
    }
    assert result.error.code == "content_conflict" and result.error.retryable


@pytest.mark.parametrize("error", [RuntimeError("SECRET"), GatewayError("secret", "SECRET")])
async def test_unexpected_contextual_errors_stay_sanitized(tmp_path, error):
    async def handler(arguments, ctx):
        raise error

    registry, call = await prepare(handler)
    result = await registry.execute(call, context(tmp_path))
    assert "SECRET" not in str(result)
    assert result.result.is_error
    assert json.loads(result.result.content)["error"]["code"] == "tool_execution_error"


@pytest.mark.parametrize("data", [{"number": float("nan")}, {"value": object()}, {"s": "\ud800"}])
async def test_invalid_structured_output_is_not_persisted_or_streamed(tmp_path, data):
    async def handler(arguments, ctx):
        return ToolOutput(data)

    registry, call = await prepare(handler)
    result = await registry.execute(call, context(tmp_path))
    assert result.error.code == "invalid_tool_result"
    assert json.loads(result.result.content)["ok"] is False


async def test_structured_output_byte_budget_counts_utf8_and_envelope(tmp_path):
    async def handler(arguments, ctx):
        return ToolOutput({"text": "汉" * 22000})

    registry, call = await prepare(handler)
    result = await registry.execute(call, context(tmp_path))
    assert result.error.code == "tool_output_too_large"
    assert len(result.result.content.encode()) < 1024


async def test_contextual_timeout_cleans_handler_and_returns_structured_failure(tmp_path):
    finished = asyncio.Event()

    async def handler(arguments, ctx):
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()

    registry, call = await prepare(handler, timeout_seconds=0.01)
    ctx = context(tmp_path)
    result = await registry.execute(call, ctx)
    assert finished.is_set()
    assert result.error.code == "tool_timeout"
    assert json.loads(result.result.content)["error"]["code"] == "tool_timeout"
    with pytest.raises(asyncio.CancelledError):
        ctx.check_cancelled()


async def test_caller_stop_propagates_cancellation_and_signals_context(tmp_path):
    started = asyncio.Event()
    finished = asyncio.Event()

    async def handler(arguments, ctx):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()

    registry, call = await prepare(handler)
    ctx = context(tmp_path)
    task = asyncio.create_task(registry.execute(call, ctx))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set()
    with pytest.raises(asyncio.CancelledError):
        ctx.check_cancelled()


async def test_existing_single_argument_tools_keep_their_contract(tmp_path):
    async def handler(arguments):
        return arguments.text

    tool = RegisteredTool("legacy", "Existing tool", Input, handler)
    registry = ToolRegistry([tool])
    call = await registry.prepare(
        ToolCallPart(id="call-1", name="legacy", arguments={"text": "hello"}), ["legacy"]
    )
    result = await registry.execute(call, context(tmp_path))
    assert result.result.content == "hello"
    assert not registry.requires_context(["legacy"])
    assert "requires_context" not in registry.snapshot(["legacy"])[0]
